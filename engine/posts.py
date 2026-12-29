"""An engine run (engine/report.EngineReport) as text: the Discord post, the report file, and the signature that says
whether a re-check has anything new. Formatting only: nothing is fetched or decided here.

A post reads in this order, inside Discord's limit: the IR lock warning, what to do before the next tip, then the rest
(later moves, plans for IR players still out, matchup score and top-N race, injury statuses, news). Too long: lines are
shortened, then left out, from the end up. The moves before the next tip keep their ids whatever happens.

Adds, drops and IR moves lock at the day's first tip. The first re-check of a day is their last call: it is posted again
while one is open (agents/orchestrator.recheck). After that tip they never stand under "before the next tip": they count
from the next game day, and a re-check (`lineup_only`) leaves them out.
"""
import re
from datetime import datetime

from core.league_settings import current, tz_label
from core.notify import DISCORD_LIMIT
from core.proposal import Proposal, proposal_id
from engine.moves import Move
from engine.report import EngineReport, players_in

ROSTER_KINDS = ("add_drop", "ir")
NEWS_LINES = 3
LONG, SHORT = 230, 110          # characters of a news line, in full and shortened
WATCH = 180                     # ... of the league watch's first flag
EV_SHOWN = 0.5                  # a benched player expected to score less than this gives up nothing
ADDS_LISTED = 8


def tidy(text: str) -> str:
    """One period after a name that ends in one ("Jr.")."""
    return re.sub(r"(?<=\b[JS]r\.)\.(?!\.)", "", text)


def is_engine(r) -> bool:
    return isinstance(r, EngineReport)


# ---------------- the post ----------------

def post_text(r: EngineReport, head: str = "", limit: int = DISCORD_LIMIT, last_call: bool = False,
              lineup_only: bool = False) -> str:
    tip = next_tip(r)
    now_, later = [], []
    for p in r.actions:
        waits = r.rosters_locked and p.kind in ROSTER_KINDS
        (later if waits or (p.closes_at and tip and p.closes_at > tip) else now_).append(p)
    lines = [(head,)] if head else []
    if last_call:
        lines += [(f"**Last call** for adds, drops and IR moves: rosters lock at {r.roster_win.closes_at:%H:%M}, the day's first "
                   "tip.",)]
    lines += [(f"**{r.team_name}**: {r.now:%a %b %d %H:%M} {tz_label()}",), (r.win.describe(r.now), "")]
    lines += [(x,) for x in ([] if lineup_only else lock_lines(r))]
    if r.tracking is not None and r.tracking.entries:
        from agents.formatting import tracking_lines
        lines += [("Tracked:",)] + [(f"- {x}",) for x in tracking_lines(r.tracking, short=True)]
    lines += [(f"**Before the next tip ({tip:%a %H:%M})**" if tip else "**Now**",)]
    lines += [move_forms(r, p) for p in now_] or [("- Nothing to do.",)]
    last = (f"Report: reports/{r.now:%Y-%m-%d}.md",)
    if lineup_only:
        lines += status_forms(r) + [(f"- {x}",) for x in r.notes]
        lines += [(f"Rosters are locked: adds, drops and IR moves count from {roster_day(r)}. They come with the next full "
                   "post.", "")]
        return fit(lines, last, limit)
    lines += [("**Then**" if not r.rosters_locked else
               f"**Adds, drops and IR moves: rosters are locked, so they count from {roster_day(r)}**",)]
    lines += [move_forms(r, p) for p in later]
    lines += [ir_plan_forms(r, m) for m in r.ir_plans]
    lines += [(f"- {x}",) for x in (adds_line(r), matchup(r)) if x]
    lines += [(f"- {x}",) for x in r.notes]
    lines += status_forms(r) + [news_forms(x) for x in news(r)[:NEWS_LINES]] + watch_forms(r)
    return fit(lines, last, limit)


def roster_day(r: EngineReport) -> str:
    """The game day a roster move made now counts from."""
    return f"{r.roster_win.closes_at:%a %b %d}" + (", the next matchup" if new_matchup(r) else "")


def new_matchup(r: EngineReport) -> bool:
    """The roster moves are for the matchup after the one being played: "this week" is that one."""
    return r.moves.matchup > r.matchup


def fit(lines: list[tuple[str, ...]], last: tuple[str, ...], limit: int) -> str:
    """The lines joined, `last` at the end. Each line is its forms, longest first ("" = may be left out). While the text is
    too long, the line nearest the end that has a shorter form takes it; if that isn't enough, lines go from the end."""
    at = [0] * len(lines)

    def text(n: int = len(lines)) -> str:
        return tidy("\n".join([t for f, i in list(zip(lines, at))[:n] if (t := f[i])] + list(last)))
    while len(text()) > limit:
        i = next((i for i in reversed(range(len(lines))) if at[i] < len(lines[i]) - 1), None)
        if i is None:
            break
        at[i] += 1
    n = len(lines)
    while n > 1 and len(text(n)) > limit:
        n -= 1
    return text(n)


def next_tip(r: EngineReport) -> datetime | None:
    return next((t for t in sorted(r.win.target_slate.tips) if t > r.now), r.win.closes_at)


def lock_lines(r: EngineReport) -> list[str]:
    who = r.moves.result.healthy_on_ir
    if not who:
        return []
    names = " and ".join(f"{a.name} ({a.tag})" for a in who)
    return [f"!! IR roster lock: {names} on IR but not OUT. ESPN blocks every add until {'he is' if len(who) == 1 else 'they are'} "
            "activated or dropped."]


def _by(p: Proposal) -> str:
    return f"By {p.closes_at:%a %H:%M}." if p.closes_at else ""


def _asset(r: EngineReport, pid):
    b = r.moves.board
    return next((a for a in b.roster + b.pool if a.player_id == pid), None)


def _named(r: EngineReport, pid, name: str) -> str:
    a = _asset(r, pid)
    return f"{name} ({a.fpg:.1f} FP/G)" if a is not None and a.fpg is not None else name


def move_forms(r: EngineReport, p: Proposal) -> tuple[str, str]:
    """(in full, shortened): what, why, points this week and rest of season, what we give up, the deadline, the id."""
    if p.kind == "lineup":
        return lineup_forms(r, p)
    m = p.move
    lead = ""
    if m.get("add"):
        games = sum(1 for d in r.moves.days if (o := r.moves.board.outlooks.get(d, {}).get(m["add_id"])) and o.game)
        a = _asset(r, m["add_id"])
        form = f", {a.fpg:.1f} FP/G" if a is not None and a.fpg is not None else ""
        why = f"{m['add']} has {games} game(s) left this matchup{form}"
        locked, claim = bool(r.moves.result.healthy_on_ir), m.get("via") == "waivers"
        lead = {(True, True): "After the IR move: waiver claim. ", (True, False): "After the IR move. ",
                (False, True): "Waiver claim. "}.get((locked, claim), "")
    else:
        why = f"{m['activate']} is not OUT anymore, so no add can go through until he is active"
    twin = next(iter(same_drop(r, m.get("drop"), before=p)), None)
    lead = f"Instead of `{twin}` (same drop). {lead}" if twin else lead
    give = _named(r, m.get("drop_id"), m["drop"]) if m.get("drop") else \
        f"nothing ({m['to_ir']} is OUT and goes to IR)" if m.get("to_ir") else "nothing (open roster spot)"
    pts = f"{p.week_fp:+.1f} this week, {p.ros_fp:+.0f} rest of season"
    hits = reported(r, p)
    checks = [c for c in p.checks if c.startswith("The official injury report")]
    full = f"- `{p.id}` **{p.title}**. {lead}Why: {why}. {pts}. We give up: {give}. {_by(p)}" + "".join(f" {c}" for c in checks)
    short = f"- `{p.id}` {p.title}. {lead}Why: {'IR lock' if 'activate' in m else why}. {pts}. We give up: {give}. {_by(p)}" \
        + "".join(f" Official report: {name} {status}." for name, status in hits)
    return full, short


def same_drop(r: EngineReport, name: str | None, before: Proposal | None = None) -> list[str]:
    """The ids of the proposed moves (those listed ahead of `before`) that drop this player: only one of them can be made."""
    ps = r.actions if before is None else r.actions[:next(i for i, p in enumerate(r.actions) if p is before)]
    return [p.id for p in ps if name and p.move.get("drop") == name]


def reported(r: EngineReport, p: Proposal) -> list[tuple[str, str]]:
    """(name, status) of the players in a move whom the official report has OUT or DOUBTFUL."""
    return [(name, hit[1]) for pid, name in players_in(p).items() if (hit := r.injuries.ruled_out(pid, r.moves.days))]


def lineup_forms(r: EngineReport, p: Proposal) -> tuple[str, str]:
    plan = r.lineup
    ids = {c.name: c.player_id for c in plan.cands}
    changes = p.move["changes"]
    starts = [f"{n} ({to})" for n, frm, to in changes if to != "BE" and frm in ("BE", "")]
    shifts = [f"{n} {frm} to {to}" for n, frm, to in changes if to != "BE" and frm not in ("BE", "")]
    sits = [n for n, _, to in changes if to == "BE"]

    def what(sat: list[str]) -> str:
        return "; ".join(x for x in (f"start {', '.join(starts)}" if starts else "", f"bench {', '.join(sat)}" if sat else "",
                                     f"move {', '.join(shifts)}" if shifts else "") if x)
    lost = [f"{n} ({plan.outlooks[ids[n]].ev:.1f} expected)" for n in sits if n in ids and plan.outlooks[ids[n]].ev >= EV_SHOWN]
    tail = (f"Why: the best lineup is worth {plan.best.ev:.0f}, the current one {plan.current_ev:.0f}. {p.week_fp:+.1f} this week, "
            f"rest of season unchanged. We give up: {', '.join(lost) or 'nothing'}. {_by(p)}")
    warn = "".join(f" {c}" for c in p.checks if "is also the drop in" in c)
    return (f"- `{p.id}` **Lineup**: {what([f'{n} ({why_not(r, ids.get(n))})' for n in sits])}. {tail}{warn}",
            f"- `{p.id}` Lineup: {what(sits)}. {tail}{warn}")


def why_not(r: EngineReport, pid) -> str:
    """Why a player sits: no game, what is reported about him, or his expected points."""
    o = r.lineup.outlooks.get(pid)
    if o is None or o.game is None:
        return "no game"
    if (s := r.injuries.status(pid, r.lineup.day)) and s[0] not in ("AVAILABLE", "BACK"):
        return f"{s[0]}, {s[1]}"
    a = _asset(r, pid)
    if a is not None and a.out:
        return f"{a.tag}, ESPN"
    return f"{o.ev:.1f} expected"


def ir_plan_forms(r: EngineReport, m: Move) -> tuple[str, str]:
    a = m.activate
    clash = same_drop(r, m.drop.name if m.drop else None)
    only = f", if you make none of {', '.join(f'`{x}`' for x in clash)}" if len(clash) > 1 else \
        f", if you don't make `{clash[0]}`" if clash else ""
    back = f" (back about {datetime.fromisoformat(a.expected_return):%a %b %d})" if a.expected_return else ""
    what = f"IR {m.to_ir.name}" if m.to_ir else f"drop {m.drop.name}" if m.drop else "use the open spot"
    give = f" We give up: {m.drop.name}{f' ({m.drop.fpg:.1f} FP/G)' if m.drop.fpg is not None else ''}." if m.drop else ""
    pts = f"{m.week_gain:+.1f} this week, {m.ros_fp:+.0f} rest of season"
    return (f"- When ESPN clears {a.name}{back}: {what}{only}. {pts}.{give} The id comes with the move.",
            f"- When ESPN clears {a.name}: {what}{only}, {pts}.")


def adds_line(r: EngineReport) -> str:
    if r.moves.acq is None:
        return ""
    used, limit = r.moves.acq
    adds, of = ("Adds for the next matchup", "in it") if new_matchup(r) else ("Adds", "this matchup")
    if used >= limit:
        return f"{adds}: none left {of} ({used}/{limit} used)."
    if any(p.move.get("add") for p in r.actions):
        return f"{adds}: {used}/{limit} used."
    return f"{adds}: hold, nobody free beats our cheapest drop by enough ({used}/{limit} used)."


def matchup(r: EngineReport) -> str:
    from agents.formatting import matchup_line
    return matchup_line(r.week) if r.week is not None else ""


def day_statuses(r: EngineReport) -> list[tuple[int, str, str, str]]:
    """(player id, name, status, source) of our players with a game on the day of the lineup: what is reported, else ESPN's
    own tag."""
    out = []
    for c in r.lineup.cands:
        s, a = r.injuries.status(c.player_id, r.lineup.day), _asset(r, c.player_id)
        if s is None and a is not None and a.tag not in (None, "ACTIVE"):
            s = a.tag, "ESPN"
        if s and s[0] not in ("AVAILABLE", "BACK") and c.has_game:
            out.append((c.player_id, c.name, *s))
    return out


def status_forms(r: EngineReport) -> list[tuple[str, ...]]:
    """What is reported about our players for the day of the lineup; early: said so, with the next check."""
    got = [f"{name} {tag} ({source})" for _, name, tag, source in day_statuses(r)]
    if not got and not r.injuries.early:
        return []
    when = f"{datetime.fromisoformat(r.lineup.day):%a %b %d}"
    tail = ""
    if r.injuries.early:
        tail = " They can still change" + (f": next check {r.next_check:%a %H:%M}" if r.next_check else "") + "."
        if r.injuries.report_at:
            tail += " A player missing from the official report isn't counted as healthy yet."
    head = f"- Injury statuses for {when}{' (early)' if r.injuries.early else ''}: "
    return [(head + (", ".join(got) or "none reported for us") + "." + tail, head + (", ".join(got) or "none for us") + ".")]


def news(r: EngineReport) -> list[str]:
    return [line for line, _ in news_items(r)]


def news_items(r: EngineReport) -> list[tuple[str, object]]:
    """(line, its engine/digest.Entry or None) of the news on our players and the opponent's: one line a player, the most
    telling one. Left out: what an alert has posted already, and a status the post's own status line shows."""
    if r.news is None:
        return []
    from agents.news_digest import change_text, mismatch_text, status_text
    d, shown, out = r.news, {pid: tag for pid, _, tag, _ in day_statuses(r)}, {}
    for c in d.changes:
        if not c.get("said"):
            out.setdefault(c["pid"], (change_text(c, d.groups), None))
    for w, i in d.mismatches:
        out.setdefault(w.pid, (mismatch_text(w, i), None))
    for e in d.urgent():
        pid, tag = e.player.pid, getattr(e.item, "tag", None)       # the older digest's entries have neither
        if not getattr(e, "said", False) and not (tag and e.item.day == r.lineup.day and shown.get(pid) == tag):
            out.setdefault(pid, (e.line(), e))
    for c in d.status:
        if d.groups.get(c["pid"]) in ("ours", "opp") and not c.get("said") and not (c["kind"] == "status" and c["pid"] in shown):
            out.setdefault(c["pid"], (status_text(c, d.groups), None))
    return list(out.values())


def shown_news(r: EngineReport, text: str) -> list:
    """The entries of the engine's digest whose line made it into the post `text`."""
    return [e for line, e in news_items(r)[:NEWS_LINES] if e is not None and news_forms(line)[1].rstrip(".")[:60] in text]


def news_forms(x: str) -> tuple[str, str, str]:
    def cut(n: int) -> str:
        return x if len(x) <= n else x[:n - 3].rstrip() + "..."
    return f"- News: {cut(LONG)}", f"- News: {cut(SHORT)}", ""


def watch_forms(r: EngineReport) -> list[tuple[str, str]]:
    """A suspicious trade or handoff between other teams."""
    f = r.watch.flagged if r.watch is not None else []
    if not f:
        return []
    first = f[0] if len(f[0]) <= WATCH else f[0][:WATCH - 3].rstrip() + "..."
    return [(f"- League watch: {len(f)} flag(s). {first}" + (" (more in the report)" if len(f) > 1 or len(f[0]) > WATCH else ""), "")]


# ---------------- anything new? ----------------

def move_key(r: EngineReport, kind: str, move: dict) -> str:
    """The move itself, whatever id it was posted under: its deadline and, for a roster move, the day it counts from move
    with the clock and don't count; of a lineup, who comes in and who with a game sits (which idle player makes room, and in
    which slot a starter stands, changes no points)."""
    if kind == "lineup":
        return lineup_move_key(r.lineup.cands, move)
    return f"{kind}:{proposal_id(kind, {k: v for k, v in move.items() if k not in ('closes_at', 'period')})}"


def lineup_move_key(cands: list, move: dict) -> str:
    plays = {c.name for c in cands if c.has_game}
    changes = [[n, to] for n, to in lineup_moves(move) if to or n in plays]
    return f"lineup:{proposal_id('lineup', {'period': move['period'], 'changes': changes})}"


def lineup_moves(move: dict) -> list[list]:
    """[player, does he start?] of everyone a lineup proposal takes in or out."""
    return sorted([n, to != "BE"] for n, frm, to in move["changes"] if (frm in ("BE", "")) != (to == "BE"))


def lineup_set(r: EngineReport, moves: list[list]) -> bool:
    """Does ESPN's lineup have these players in and out by now: did the user make the change?"""
    now_ = {c.name: c.current_slot in current().starter_slots for c in r.lineup.cands}
    return bool(moves) and all(now_.get(n) == starts for n, starts in moves)


def still_stands(r: EngineReport, earlier: list[dict]) -> list[dict]:
    """The proposals of the day's file so far (as dicts) that this run makes again under another id: a quiet re-check isn't
    posted, so the id in the last post has to stay findable."""
    now_, ids = {move_key(r, p.kind, p.move) for p in r.proposals}, {p.id for p in r.proposals}
    return [d for d in earlier if d["id"] not in ids and move_key(r, d["kind"], d["move"]) in now_]


def signature(r: EngineReport) -> list[str]:
    """What makes a re-check worth a post: its moves (`move_key`), the IR lock, a player in a move whom the official report
    rules out, and tracked moves. Trades and failed sources don't count."""
    sig = [move_key(r, p.kind, p.move) for p in r.actions]
    sig += sorted({f"reported:{name}:{status}" for p in r.actions for name, status in reported(r, p)})
    sig += lock_lines(r)
    if r.tracking is not None:
        sig += sorted(f"tracked:{e['decision']}:{e['id']}" for e in r.tracking.entries)
    return sig


def lineup_key(sig: list[str]) -> list[str]:
    """The lineup's part of a signature."""
    return [x for x in sig if x.startswith("lineup:")]


def lineup_news(r: EngineReport, last: list[str], until: datetime | None) -> bool:
    """With rosters locked: is there anything new about the lineup since the last post (`last` = its signature, `until` =
    when its lineup closed)? A lineup that is no longer proposed is news only while it could still be set."""
    now_, said = lineup_key(signature(r)), lineup_key(last)
    if now_:
        return now_ != said
    return bool(said) and until is not None and r.now < until


# ---------------- the report file ----------------

def render_markdown(r: EngineReport) -> str:
    from tabulate import tabulate

    from agents.formatting import league_lines, tracking_lines, week_lines
    from agents.orchestrator import proposal_md
    w, mv = r.win, r.moves
    trades = [p for p in r.proposals if p.kind == "trade"]

    def table(rows, headers) -> list[str]:
        return [tabulate(rows, headers=headers, tablefmt="github"), ""]

    out = [f"# {r.team_name}: report {r.now:%a %b %d %Y, %H:%M} {tz_label()}", "", f"**{w.describe(r.now)}**", "",
           f"Stats final through period {w.stats_final_through}"
           + ("." if w.phase == "stats_final" else " (tonight's numbers are partial: don't judge players on them yet)."), ""]
    out += [f"**{r.roster_win.describe(r.now)}**", ""] if r.rosters_locked else []
    out += [f"**{x}**" for x in lock_lines(r)] + ([""] if lock_lines(r) else [])
    out += [f"## Proposals ({len(r.actions)})", ""] + ([] if r.actions else ["No moves proposed.", ""])
    for p in r.actions:
        out += proposal_md(p)
    out += ["## Injury sources", ""] + [f"- {x}" for x in source_lines(r)] + [f"- {x}" for x in r.notes] + [""]
    if r.tracking is not None and r.tracking.entries:
        out += ["## Action tracking", ""] + [f"- {x}" for x in tracking_lines(r.tracking)] + [""]
    if r.news is not None:
        from agents.news_digest import news_lines
        out += ["## News", ""] + news_lines(r.news) + [""]

    plan = r.lineup
    slot = plan.best.starters
    out += ["## Lineup", "", f"Expected {plan.best.ev:.1f} FP, current lineup {plan.current_ev:.1f}. Expected = chance he plays x "
            "projection.", ""]
    out += table([[c.name, c.current_slot, slot.get(c.player_id, "BE"), why_not(r, c.player_id) if c.player_id not in slot else "",
                   f"{o.p:.2f}" if o.avail else "-", f"{o.pred.fp:.1f}" if o.pred else "-", f"{o.ev:.1f}"]
                  for c in sorted(plan.cands, key=lambda c: -c.ev) if (o := plan.outlooks[c.player_id])],
                 ["Player", "Now", "Best", "Why he sits", "P(plays)", "If he plays", "Expected"])

    out += ["## Adds considered", "", adds_line(r), ""]
    if mv.result.best_by_add:
        out += table([[m.add.name, m.drop.name if m.drop else f"IR {m.to_ir.name}" if m.to_ir else "open spot",
                       f"{m.week_gain:+.1f}", f"{m.ros_fp:+.0f}", f"{m.score:+.1f}"] for m in mv.result.best_by_add[:ADDS_LISTED]],
                     ["Add", "Drop", "This week", "Rest of season", "Score"])
        out += [f"Score = this week + {mv.ros_w:.2f} x what the add is worth over the best free agent for the rest of the season "
                f"- the same for the drop, in full. Weight: {mv.ros_label}.", ""]
    if r.ir_plans:
        out += ["## When ESPN clears them (still OUT on IR)", ""] + [ir_plan_forms(r, m)[0] for m in r.ir_plans] + [""]

    if r.week is not None:
        wl = week_lines(r.week, tablefmt="github")
        out += [f"## {wl[0]}", ""] + wl[1:] + [""]
    out += ["## Trades: a fairness check", "",
            "Not in the posts: replayed over the season, the engine's own trade ideas showed no gain. Use them to judge an offer.", ""]
    out += ([x for p in trades for x in proposal_md(p)] if trades else ["None within the fairness limits.", ""])
    if r.watch is not None:
        out += ["## League", ""] + league_lines(r.watch, tablefmt="github") + [""]
    out += ["---", "No changes were made. Nothing executes without your explicit approval."]
    return tidy("\n".join(out) + "\n")


def source_lines(r: EngineReport) -> list[str]:
    s, inj = current(), r.injuries
    out = ["ESPN news: read before this run, for the lineup, the moves and the trades."]
    if s.official_report:
        out.append(f"official injury report: {inj.report_at:%a %H:%M}, for the lineup and the alerts; moves and trades only name what "
                   "it says." if inj.report_at else "official injury report: none read.")
    if inj.early:
        out.append("Early: the statuses can still change before the first tip, and a player missing from the official report isn't "
                   "counted as healthy.")
    out.append(f"Absence curve: {'on' if s.absence_curve else 'off'}.")
    return out
