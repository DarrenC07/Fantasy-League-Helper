"""Orchestrator: runs the agents in order, writes the dated report, records decisions.

Two engines behind one switch (league.toml `engine_posts`): on, every full run is engine/report.py and its text is
engine/posts.py, and a run that fails falls back to the older agents and says so in the post; off, the older agents below
run alone. `run_daily`, `post_text`, `post_signature` and `write_report` are the same calls for both.

The older agents (`run_agents`), in order: web news refresh (RotoWire + NBC, agents/web_news.py) -> timing -> projection adjustments (availability,
role, rest: agents/adjustments.py, every ROS number below uses them) -> lineup -> scout (with game-log
+ news checks) -> IR options -> week projection -> news digest (ours / opponent / top FAs, team changes)
-> trade valuation contexts -> league watcher (report lines only, no proposals; trades valued by the
analyst) -> trade analyst (fair trade ideas, kind="trade" proposals).

Files (all under reports/, gitignored):
- YYYY-MM-DD.md               human report (re-running on the same day overwrites it; gitignored)
- YYYY-MM-DD.proposals.json   the same proposals, machine-readable (decide.py looks ids up here; gitignored)
- decisions.jsonl             one line per approve/reject decision, plus the action tracker's taken / not taken /
                              cancelled / superseded lines (agents/action_tracker.py; gitignored: personal data)
Read-only toward ESPN.
"""
import json
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from core.config import ROOT
from core.league_settings import current, tz_label
from core.proposal import Proposal

REPORTS = ROOT / "reports"
CACHE = ROOT / "cache"
LOOKBACK_REPORTS = 7  # decide.py searches proposal files from this many most recent days


@dataclass
class DailyReport:
    now: datetime
    team_name: str
    win: object
    plan: object
    week: object
    scout: object
    ir: object = None
    watch: object = None
    trades: object = None
    news: object = None
    adjust: object = None
    proposals: list[Proposal] = field(default_factory=list)
    tracking: object = None          # agents/action_tracker.TrackReport from just before this run
    engine_error: str | None = None  # the rebuilt engine was asked first and failed with this
    roster_win: object = None        # core.timing.roster_window: add/drops, IR moves and trades (None = `win`)


def run_daily(league, me, year: int, now: datetime | None = None):
    """One full run -> engine.report.EngineReport or DailyReport (see the module's text)."""
    now = now or datetime.now()
    if not current().engine_posts:
        return run_agents(league, me, year, now)
    from engine import report
    try:
        return report.run(league, me, year, now)
    except Exception as e:  # noqa: BLE001 - the older post must still go out
        traceback.print_exc()
        r = run_agents(league, me, year, now)
        r.engine_error = type(e).__name__
        return r


def is_engine(r) -> bool:
    if not current().engine_posts:
        return False
    from engine import posts
    return posts.is_engine(r)


def run_agents(league, me, year: int, now: datetime | None = None) -> DailyReport:
    from agents.ir_options import run_ir
    from agents.league_watcher import run_watch, week_projection
    from agents.lineup_optimizer import plan_lineup
    from agents.trade_analyst import assess_completed, league_contexts, run_trades
    from agents.waiver_scout import run_scout
    from core.timing import decision_window, roster_window

    from agents import web_news
    from agents.news_digest import pool_teams, run_news, save_watch, top_free_agents

    now = now or datetime.now()
    web_news.activate(now)   # RotoWire + NBC: every news check below (scout, IR, trades) merges them
    win = decision_window(league, now)
    roster_win = roster_window(league, win)     # after the first tip: the next game day
    from agents import adjustments
    from agents.news_digest import opponent
    from agents.waiver_scout import fetch_pool
    raw_pool = fetch_pool(league)
    try:
        opp_team = opponent(league, me)
        news_ids = [p.playerId for t in (me, opp_team) if t is not None for p in t.roster]
        adjust = adjustments.activate(league, win, now, raw_pool, news_ids=news_ids)
    except Exception as e:  # noqa: BLE001 - adjustments must never sink the morning report
        adjustments.deactivate()
        adjust = None
        print(f"projection adjustments failed ({type(e).__name__}: {e})")
    plan = plan_lineup(league, me, year, win, now)
    scout = run_scout(league, me, year, roster_win, now, raw_pool)
    ir = run_ir(league, me, year, roster_win, now, scout)
    week = week_projection(league, me, year, win, now)
    from agents.live_alerts import save_week_totals
    save_week_totals(week, now)  # the live alerts' "before" for a trade's top-5 effect
    fas = top_free_agents(scout)
    save_watch(week.matchup, week.opp, fas, now)   # the alert poll's opponent + FA list
    try:
        news = run_news(league, me, week.opp, fas, now, "report", extra_teams=pool_teams(scout.pool),
                        espn_info=adjust.espn_info if adjust is not None else None)
    except Exception as e:  # noqa: BLE001 - news must never sink the morning report
        news = None
        print(f"news digest failed ({type(e).__name__}: {e})")
    ctxs = league_contexts(league, year, roster_win, now, scout.pool) if current().before_deadline(now) else None
    watch = run_watch(league, me, year, now, week,
                      assess=(lambda tr: assess_completed(ctxs[0], tr)) if ctxs else None)
    trades = run_trades(league, me, year, roster_win, now, standings=watch.standings, contexts=ctxs)
    proposals = ([p for p in [plan.proposal(win.closes_at)] if p] + list(ir.proposals) + list(scout.proposals)
                 + list(trades.proposals))
    proposals, expired = drop_expired(proposals, now)
    for p in expired:   # safety net: an agent bug must never send a move whose deadline already passed
        print(f"dropped expired proposal {p.id} ({p.title}): deadline {p.closes_at:%a %H:%M} already passed")
    return DailyReport(now, me.team_name, win, plan, week, scout, ir, watch, trades, news, adjust, proposals,
                       roster_win=roster_win)


def drop_expired(proposals: list[Proposal], now: datetime) -> tuple[list[Proposal], list[Proposal]]:
    """(still actionable, already past their deadline). A proposal without a deadline is kept."""
    keep = [p for p in proposals if p.closes_at is None or p.closes_at > now]
    return keep, [p for p in proposals if p not in keep]


def run_tracked(league, me, year: int, now: datetime, reports_dir: Path | None = None, cache_dir: Path | None = None,
                write: bool = True):
    """A full run: action tracking first (our ESPN moves vs the open proposals), then `run_daily`; this run is
    the recompute after any match. Every scheduled run uses it (morning report, post-final, pre-lock re-checks),
    so a move made before a re-check is logged and its proposal closed. `write=False` = dry run: nothing goes to
    decisions.jsonl or the tracking state (the caller writes the report wherever it likes)."""
    from agents.action_tracker import CACHE, finish_recompute, run_tracking
    cache_dir = cache_dir or CACHE
    try:
        tracking = run_tracking(league, me, now, reports_dir, cache_dir, write=write)
    except Exception as e:  # noqa: BLE001 - tracking must never sink the report
        tracking = None
        print(f"action tracking failed ({type(e).__name__}: {e})")
    from core.run_schedule import RunState
    pending = RunState.load(cache_dir).recompute_pending   # an alert poll matched a move but had no time to re-run
    report = run_daily(league, me, year, now)
    report.tracking = tracking
    if tracking is not None and (tracking.recompute or pending):
        finish_recompute(tracking, report.proposals, now, reports_dir, cache_dir, write=write)
    return report


# ---------------- rendering ----------------

def _fmt_num(x, spec):
    return "-" if x is None else format(x, spec)


def proposal_md(p: Proposal) -> list[str]:
    out = [f"### `{p.id}` · {p.kind} · {p.title}", ""]
    if p.how:
        out.append(f"- **How:** {p.how}")
    out += [f"- **Why:** {p.why}",
            f"- **This week:** {_fmt_num(p.week_fp, '+.1f')} FP · **Rest of season:** {_fmt_num(p.ros_fp, '+.0f')} FP",
            f"- **We give up:** {p.give_up}",
            f"- **Deadline:** {p.closes_at:%a %b %d %H:%M} {tz_label()}" if p.closes_at else "- **Deadline:** -"]
    if p.checks:
        out.append("- **Checks:**")
        out += [f"  - {c}" for c in p.checks]
    out += [f"- **Decide:** `python scripts/decide.py {p.id} approve` or `... {p.id} reject \"note\"`", ""]
    return out


def render_markdown(r) -> str:
    if is_engine(r):
        from engine import posts
        return posts.render_markdown(r)
    from agents.formatting import (TABLE_NOTE, league_lines, lineup_lines, recommendation,
                                   scout_summary_lines, scout_table, top_streams_lines, trade_lines,
                                   week_lines)

    w = r.win
    lines = [f"# {r.team_name}: daily report {r.now:%a %b %d %Y, %H:%M} {tz_label()}", "",
             f"**{w.describe(r.now)}**", "",
             *([f"**{r.roster_win.describe(r.now)}**", ""] if rosters_locked(r) else []),
             f"Stats final through period {w.stats_final_through}"
             + ("." if w.phase == "stats_final" else " (tonight's numbers are partial: don't judge players on them yet)."),
             "", f"## Proposals ({len(r.proposals)})", ""]
    if not r.proposals:
        lines += ["No moves proposed.", ""]
    for p in r.proposals:
        lines += proposal_md(p)

    if r.tracking is not None and r.tracking.entries:
        from agents.formatting import tracking_lines
        lines += ["## Action tracking", ""] + [f"- {x}" for x in tracking_lines(r.tracking)] + [""]

    if r.news is not None:
        from agents.news_digest import news_lines
        lines += ["## News", ""] + news_lines(r.news) + [""]

    if r.adjust is not None:
        from agents.adjustments import report_lines
        lines += ["## Projection adjustments", ""] + report_lines(r.adjust, adjust_focus(r)) + [""]

    lines += ["## Lineup", ""]
    for line in lineup_lines(r.plan, tablefmt="github"):
        lines += [line, ""]

    lines += ["## Waiver / streaming scout", ""]
    lines += [f"- {x}" for x in scout_summary_lines(r.scout)] + [""]
    if r.scout.shown:
        lines += [scout_table(r.scout, tablefmt="github"), "", TABLE_NOTE.replace("\n", " "), ""]
    rec = recommendation(r.scout)
    if rec:
        lines += [f"**{rec}**", ""]
    st = top_streams_lines(r.scout, r.week)
    if st:
        lines += ["### Top streaming options", ""] + [f"- {x}" for x in st] + [""]

    if r.ir and r.ir.entries:
        lines += ["## IR options", "", "Auto-reactivate is OFF; each return needs an active-roster spot "
                  "(a drop or a swap with an OUT player). Each option has its own id: approve at most one per player. "
                  "This week = vs leaving him on IR (a possible return counts at 75%). ROS = what the drop is worth "
                  "over replacement after this matchup: his raw FP minus the best free agent at a compatible "
                  "position (he comes back either way, so who we lose is the only rest-of-season difference).", ""]
        lines += [f"- {w}" for w in r.ir.warnings]
        for e in r.ir.entries:
            when = (f"return {e.return_day:%a %b %d}" if e.return_day else "no return date") + (
                f", first game back {e.first_tip:%a %H:%M}" if e.first_tip and e.options else "")
            lines.append(f"- **{e.name}** ({e.status}, {when}): {e.news}")
            for o in e.options:
                if o.action == "keep":
                    lines.append("  - keep on IR: 0 this week (allowed while he is OUT)")
                else:
                    verb = "drop" if o.action == "activate_drop" else "move to IR"
                    rl = f" (repl. {o.repl_name})" if o.repl_name else ""
                    lines.append(f"  - activate, {verb} {o.other.name}: {o.week_gain:+.1f} this week, "
                                 f"{o.ros_delta:+.0f} ROS{rl}")
        lines += ["- Drop candidates (lowest expected FP/G active): "
                  + ", ".join(f"{a.name} {a.fp:.1f}" for a in r.scout.lowest_active), ""]

    wl = week_lines(r.week, tablefmt="github")
    lines += [f"## {wl[0]}", ""] + wl[1:] + [""]
    if r.trades is not None:
        lines += ["## Trade ideas", ""] + [f"- {x}" for x in trade_lines(r.trades)] + [""]
    if r.watch:
        lines += ["## League", ""] + league_lines(r.watch, tablefmt="github") + [""]
    lines += ["---", "No changes were made. Nothing executes without your explicit approval."]
    return "\n".join(lines) + "\n"


def adjust_focus(r: DailyReport) -> dict[str, str]:
    """name -> ours / opp / proposal / fa: the players listed in full in the adjustments section."""
    from agents.news_digest import top_free_agents
    out = {}
    for _, name in top_free_agents(r.scout):
        out[name] = "fa"
    for p in r.proposals:
        m = p.move
        for k in ("add", "drop", "activate", "to_ir", "player"):
            if isinstance(m.get(k), str):
                out[m[k]] = "proposal"
        for k in ("give", "get"):
            for n in m.get(k) or []:
                out[n] = "proposal"
    wk = r.week
    for label, team in (("opp", getattr(wk, "opp", None)), ("ours", getattr(wk, "me", None))):
        for p in getattr(team, "roster", []) or []:
            out[p.name] = label
    return out


@dataclass(frozen=True)
class Recheck:
    """What a pre-lock re-check does with its run (`recheck`)."""
    post: bool
    last_call: bool = False         # the day's reminder of the open roster moves
    lineup_only: bool = False       # rosters are locked: only the lineup can still change tonight


def recheck(r, st, last_call: bool = True) -> Recheck:
    """`st` = core.run_schedule.RunState. A re-check with nothing new isn't posted, except the day's first one while an add,
    drop or IR move we propose is open: rosters lock at the day's first tip. After it, only the lineup is news (a move of
    ours that this run found gets the whole post). `last_call` = False: this run isn't one of the day's re-checks."""
    if not is_engine(r):
        return Recheck(not nothing_new(r, st.last_posted))
    from engine import posts
    last = st.last_posted
    if posts.lineup_set(r, st.lineup_moves):        # the lineup of the last post is on ESPN: it is gone because it was made
        last = [x for x in last if x not in posts.lineup_key(last)]
    ours = r.tracking is not None and any(e["decision"] in ("taken", "cancelled") for e in r.tracking.entries)
    if r.rosters_locked and not ours:
        until = datetime.fromisoformat(st.lineup_until) if st.lineup_until else None
        return Recheck(posts.lineup_news(r, last, until), lineup_only=True)
    last_call = (last_call and current().rosters_lock_at_first_tip and r.win.phase == "before_lock" and st.last_call != r.win.target_period
                 and any(p.kind in posts.ROSTER_KINDS for p in r.actions))
    return Recheck(last_call or not nothing_new(r, last), last_call)


def rosters_locked(r) -> bool:
    return r.roster_win is not None and r.roster_win.rosters_locked


def post_text(r, head: str = "", how: Recheck = Recheck(True)) -> str:
    """The Discord text of a full run, `head` first (engine posts keep the whole inside Discord's limit)."""
    if is_engine(r):
        from engine import posts
        return posts.post_text(r, head, last_call=how.last_call, lineup_only=how.lineup_only)
    return f"{head}\n{summary_text(r)}" if head else summary_text(r)


def rerun_text(tracked: str, r) -> str:
    """The alert poll's post after a move of ours: what was tracked, then the new run."""
    if is_engine(r):                 # its post lists the tracked moves itself
        return post_text(r, "**Re-run after your move**")
    return post_text(r, f"{tracked}\n\nRe-run after your move (new proposals):")


def summary_text(r: DailyReport) -> str:
    """The older agents' Discord summary: window, counts, proposal one-liners with ids."""
    from agents.formatting import matchup_line, top_streams_lines

    w = r.win
    out = [f"**{r.team_name}**: {r.now:%a %b %d %H:%M} {tz_label()}", w.describe(r.now)]
    if rosters_locked(r):
        out.append(r.roster_win.describe(r.now))
    if r.engine_error:
        out.insert(0, f"!! The new engine failed ({r.engine_error}). This is the older report.")
    if r.tracking is not None and r.tracking.entries:
        from agents.formatting import tracking_lines
        out += ["Tracked:"] + [f"- {x}" for x in tracking_lines(r.tracking, short=True)]
    if r.proposals:
        out.append(f"{len(r.proposals)} proposal(s):")
        ir_groups: dict[str, list[Proposal]] = {}
        for p in r.proposals:
            if p.kind == "ir":
                ir_groups.setdefault(p.move.get("activate") or p.move.get("player"), []).append(p)
                continue
            dl = f" (by {p.closes_at:%a %H:%M})" if p.closes_at else ""
            ros = f", {_fmt_num(p.ros_fp, '+.0f')} ROS" if p.kind == "trade" else ""
            out.append(f"- `{p.id}` {p.title}: {_fmt_num(p.week_fp, '+.1f')} this week{ros}{dl}")
        for name, ps in ir_groups.items():  # one line per IR player: best option + keep, rest in the report
            acts = [p for p in ps if p.move.get("action") != "keep"]
            keep = next((p for p in ps if p.move.get("action") == "keep"), None)
            parts = []
            if acts:
                b = acts[0]
                parts.append(f"best `{b.id}` drop {b.move.get('drop') or b.move.get('to_ir')} "
                             f"{_fmt_num(b.week_fp, '+.1f')} wk / {_fmt_num(b.ros_fp, '+.0f')} ROS")
            if keep:
                parts.append(f"keep `{keep.id}`")
            more = len(acts) - 1
            dl = f" (by {ps[0].closes_at:%a %H:%M})" if ps[0].closes_at else ""
            out.append(f"- IR {name}: " + "; ".join(parts) + (f"; {more} more in report" if more > 0 else "") + dl)
    else:
        out.append("No moves proposed.")
    if r.ir:
        out += [w for w in r.ir.warnings if w.startswith("!!")]
    rec_hold = not r.scout.worth and r.scout.used < r.scout.limit
    if rec_hold:
        out.append(f"Scout: hold acquisitions ({r.scout.used}/{r.scout.limit} used).")
    st = top_streams_lines(r.scout, r.week, short=True)
    if st:
        out += ["Top streams:"] + [f"- {x}" for x in st]
    wk = r.week
    if wk.opp:
        out.append(matchup_line(wk))
    if r.news is not None:
        from agents.news_digest import summary_line
        nl = summary_line(r.news)
        if nl:
            out.append(nl)
    if r.watch and r.watch.flagged:  # one line, only when something is flagged
        f = r.watch.flagged
        first = f[0] if len(f[0]) <= 220 else f[0][:217] + "..."
        out.append(f"League watch: {len(f)} flag(s). {first}" + (" (more in report)" if len(f) > 1 else ""))
    out.append(f"Report: reports/{r.now:%Y-%m-%d}.md")
    return "\n".join(out)


def mark_posted(r, now: datetime, cache_dir: Path | None = None, how: Recheck = Recheck(True)) -> None:
    """After a post: its signature for the next re-check, and (engine) the statuses and the news it told, for the alerts."""
    from core.run_schedule import RunState
    cache_dir = cache_dir or CACHE
    st = RunState.load(cache_dir)
    said, engine = post_signature(r), is_engine(r)
    if engine:
        from engine import posts
        lineup = next((p for p in r.actions if p.kind == "lineup"), None)
        st.lineup_until = lineup.closes_at.isoformat() if lineup is not None and lineup.closes_at else None
        st.lineup_moves = posts.lineup_moves(lineup.move) if lineup is not None else []
        if how.lineup_only:                         # the roster moves in the last post are still the last word on them
            said = posts.lineup_key(said) + [x for x in st.last_posted if x not in posts.lineup_key(st.last_posted)]
        if how.last_call:
            st.last_call = r.win.target_period
    st.last_posted = said
    st.save(now, cache_dir)
    if engine:
        from engine import digest, starters
        starters.remember(r, cache_dir)
        if current().engine_sections:
            digest.remember([(pid, tag, r.lineup.day) for pid, _, tag, _ in posts.day_statuses(r)], now, cache_dir,
                            [(e.player.pid, e.item) for e in posts.shown_news(r, post_text(r, how=how))])


def mark_alerted(alert, now: datetime, cache_dir: Path | None = None) -> None:
    """After a starter alert (engine/starters.StarterAlert) went out: its lineup is posted, the next re-check needn't."""
    from core.run_schedule import RunState
    from engine import posts
    if not alert.key:
        return
    cache_dir, (p,) = cache_dir or CACHE, alert.proposals
    st = RunState.load(cache_dir)
    st.last_posted = [alert.key] + [x for x in st.last_posted if x not in posts.lineup_key(st.last_posted)]
    st.lineup_until = p.closes_at.isoformat() if p.closes_at else None
    st.lineup_moves = posts.lineup_moves(p.move)
    st.save(now, cache_dir)


def nothing_new(r, last: list[str]) -> bool:
    """Is a pre-lock re-check the same as the last post (`last` = its signature)? With the engine, moves tracked in that
    post count as said."""
    sig = post_signature(r)
    return sig == ([x for x in last if not x.startswith("tracked:")] if is_engine(r) else last)


def post_signature(r) -> list[str]:
    """What makes a run worth a Discord post: its proposal ids, the loud warnings (IR lock) and tracked moves.
    A pre-lock re-check whose signature equals the last post's is logged, not posted (the handoff notes asked
    for less noise: up to four re-checks an evening). Numbers moving inside the same proposals don't count."""
    if is_engine(r):
        from engine import posts
        return posts.signature(r)
    sig = sorted(p.id for p in r.proposals)
    if r.ir:
        sig += sorted(w for w in r.ir.warnings if w.startswith("!!"))
    if r.tracking is not None:
        sig += sorted(f"{e['decision']}:{e['id']}" for e in r.tracking.entries)
    return sig


# ---------------- files ----------------

def write_report(r, reports_dir: Path = REPORTS) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    md = reports_dir / f"{r.now:%Y-%m-%d}.md"
    md.write_text(render_markdown(r), encoding="utf-8")
    side = reports_dir / f"{r.now:%Y-%m-%d}.proposals.json"
    props = [p.to_dict() for p in r.proposals]
    if is_engine(r) and side.exists():
        from engine import posts
        props += posts.still_stands(r, json.loads(side.read_text(encoding="utf-8")).get("proposals", []))
    side.write_text(json.dumps({"generated": r.now.isoformat(), "proposals": props}, indent=2, default=str), encoding="utf-8")
    return md


class UnknownProposal(LookupError):
    pass


def find_proposal(pid: str, reports_dir: Path = REPORTS, lookback: int = LOOKBACK_REPORTS) -> Proposal:
    """Most recent proposal with this id across the proposal files of the last `lookback` days.

    A day can have two files: YYYY-MM-DD.proposals.json (daily run, rewritten each run) and
    YYYY-MM-DD.alerts.proposals.json (live alerts, merged by id, see agents/live_alerts.py).
    """
    files = sorted(reports_dir.glob("*.proposals.json"), reverse=True)
    days = sorted({f.name[:10] for f in files}, reverse=True)[:lookback]
    files = [f for f in files if f.name[:10] in days]
    for f in files:
        for d in json.loads(f.read_text(encoding="utf-8")).get("proposals", []):
            if d.get("id") == pid:
                p = Proposal.from_dict(d)
                if p.id != pid:  # file edited by hand: contents no longer match the id
                    raise UnknownProposal(f"Proposal {pid} in {f.name} does not match its contents.")
                return p
    raise UnknownProposal(f"No proposal {pid!r} in the last {len(files)} report(s). Run scripts/daily.py first.")


class TradeNeedsConfirm(ValueError):
    """Approving a trade needs its own explicit confirmation (decide.py --confirm-trade)."""


def record_decision(pid: str, decision: str, note: str = "", reports_dir: Path = REPORTS,
                    now: datetime | None = None, confirm_trade: bool = False) -> dict:
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be 'approve' or 'reject'")
    p = find_proposal(pid, reports_dir)  # raises before anything is written
    if p.kind == "trade" and decision == "approve" and not confirm_trade:
        raise TradeNeedsConfirm(f"{p.title}. Trades process immediately in this league. To approve, re-run with "
                                f"--confirm-trade.")
    entry = {"timestamp": (now or datetime.now()).isoformat(timespec="seconds"), "id": pid, "kind": p.kind,
             "move": p.move, "decision": decision, "note": note,
             "closes_at": p.closes_at.isoformat() if p.closes_at else None}
    if p.kind == "trade" and decision == "approve":
        entry["trade_confirmed"] = True
    with (reports_dir / "decisions.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def read_decisions(reports_dir: Path = REPORTS) -> list[dict]:
    f = reports_dir / "decisions.jsonl"
    if not f.exists():
        return []
    return [json.loads(line) for line in f.read_text(encoding="utf-8").splitlines() if line.strip()]
