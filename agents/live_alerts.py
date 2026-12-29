"""Real-time league alerts. Read-only toward ESPN: alerts and proposals, never moves.

Each poll reads ESPN's raw activity feed, keeps the message ids it has seen in cache/seen_tx.json,
and turns every NEW move by another team into a Discord line:

- adds: one line each;
- drops: the player's LIVE status from ESPN (free agent, or on waivers with the clear time; picked up
  already = gone), our LIVE waiver position, his value over replacement and our cheapest drop. If he
  beats that drop (the scout's own bar), the alert is marked ACT NOW (free agent) or CLAIM EARLY
  (waivers) and carries a proposal id that `scripts/decide.py` can find;
- trades: the league watcher's flags (valued by the trade analyst) and the effect on the top-5 race
  (projected matchup totals now vs the last saved ones);
- news: RotoWire / NBC items newer than the last poll that are URGENT (OUT / injury / role /
  trade) for our players or our opponent's, plus team changes (ESPN proTeam vs cache/pro_teams.json, or
  a feed listing a new team before ESPN). Feeds are refetched at most every web_news.TTL_MINUTES.

The first poll ever (no seen file) only records ids, so old moves don't flood Discord.
Polling hours, the interval and the back-off on ESPN errors live here; scripts/alerts.py runs it.
"""
import json
import traceback
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from pathlib import Path

from core.config import ROOT
from core.league_settings import current, tz_label

CACHE = ROOT / "cache"
SEEN_FILE = "seen_tx.json"
TOTALS_FILE = "week_totals.json"
STATE_FILE = "alerts_state.json"
SEEN_KEEP = 3000                     # ids remembered (the feed window is 50 items)
POLL_SECONDS = 300                   # every ~5 minutes...
ACTIVE_FROM, ACTIVE_UNTIL = time(7, 0), time(1, 0)   # ...from 7 AM to 1 AM in the league's time zone
MIN_GAP_SECONDS = 60                 # guard against double-scheduled runs (keep below the task interval)
BACKOFF_CAP = 3600                   # longest wait after repeated ESPN errors
ENGINE_NEEDS_S = 180                 # an engine valuation or a new lineup takes seconds; a slow ESPN, a minute or two
WARN_AFTER = 2                       # consecutive failures before the one Discord warning

ACT_NOW, CLAIM_EARLY = "ACT NOW", "CLAIM EARLY"


# ---------------- schedule + back-off (pure) ----------------

def in_active_hours(now: datetime) -> bool:
    """Polling hours in the league's time zone (league.toml, default US/Eastern). `now` is machine-local."""
    t = now.astimezone(current().tz).time()
    return t >= ACTIVE_FROM or t < ACTIVE_UNTIL


@dataclass
class Backoff:
    """Exponential back-off on ESPN errors, with ONE Discord warning per outage."""
    failures: int = 0
    warned: bool = False
    since: str | None = None          # first failure of the current outage (iso)
    next_at: str | None = None        # no poll before this (iso)
    last_poll: str | None = None

    def delay(self) -> int:
        return POLL_SECONDS if self.failures == 0 else min(BACKOFF_CAP, POLL_SECONDS * 2 ** self.failures)

    def ready(self, now: datetime) -> bool:
        if self.next_at and now < datetime.fromisoformat(self.next_at):
            return False
        return not (self.last_poll and (now - datetime.fromisoformat(self.last_poll)).total_seconds()
                    < MIN_GAP_SECONDS)

    def fail(self, now: datetime) -> bool:
        """Record a failed poll. True = send the outage warning now (once per outage)."""
        self.failures += 1
        self.since = self.since or now.isoformat(timespec="seconds")
        self.last_poll = now.isoformat(timespec="seconds")
        self.next_at = (now + timedelta(seconds=self.delay())).isoformat(timespec="seconds")
        if self.failures >= WARN_AFTER and not self.warned:
            self.warned = True
            return True
        return False

    def ok(self, now: datetime) -> bool:
        """Record a good poll. True = an outage we warned about just ended (say so once)."""
        recovered = self.warned
        self.failures, self.warned, self.since, self.next_at = 0, False, None, None
        self.last_poll = now.isoformat(timespec="seconds")
        return recovered

    @classmethod
    def load(cls, cache_dir: Path = CACHE) -> "Backoff":
        f = cache_dir / STATE_FILE
        return cls(**json.loads(f.read_text(encoding="utf-8"))) if f.exists() else cls()

    def save(self, cache_dir: Path = CACHE) -> None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / STATE_FILE).write_text(json.dumps(self.__dict__, indent=1), encoding="utf-8")


# ---------------- seen transaction ids ----------------

def tx_key(t) -> str:
    return t.msg_id or f"{t.topic_id}|{t.action}|{t.player_id}|{t.when.isoformat()}"


def load_seen(cache_dir: Path = CACHE) -> list[str] | None:
    """Seen ids, oldest first. None = never polled (seed silently)."""
    f = cache_dir / SEEN_FILE
    return json.loads(f.read_text(encoding="utf-8")).get("ids", []) if f.exists() else None


def save_seen(ids: list[str], now: datetime, cache_dir: Path = CACHE) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / SEEN_FILE).write_text(json.dumps({"saved": now.isoformat(timespec="seconds"),
                                                   "ids": ids[-SEEN_KEEP:]}), encoding="utf-8")


def split_new(txs: list, seen: list[str] | None) -> tuple[list, list[str]]:
    """(new transactions oldest first, updated seen ids). First run: nothing is new."""
    known = list(seen or [])
    have = set(known)
    new = []
    for t in sorted(txs, key=lambda x: x.when):
        k = tx_key(t)
        if k not in have:
            have.add(k)
            known.append(k)
            if seen is not None:
                new.append(t)
    return new, known


# ---------------- dropped players ----------------

@dataclass
class DropAlert:
    team: str
    player: str
    status: str                       # FREEAGENT | WAIVERS | ONTEAM (already picked up) | UNKNOWN
    clears: datetime | None = None
    waiver_rank: int | None = None
    teams: int = 10
    move: object = None               # waiver_scout.Move: him vs our best drop
    beats: bool = False
    verdict: str = "watch"            # ACT NOW | CLAIM EARLY | BLOCKED | NO ACQUISITIONS | watch | gone
    proposal: object = None
    note: str = ""
    value: str = ""                   # what he'd do for us, in words (engine/alerts.py; else built from `move`)
    counts_from: datetime | None = None   # rosters are locked: an add made now counts from this game day


def verdict(status: str, beats: bool, blocked: bool, acq_left: int) -> str:
    if status == "ONTEAM":
        return "gone"
    if status not in ("FREEAGENT", "WAIVERS") or not beats:
        return "watch"
    if blocked:
        return "BLOCKED"
    if acq_left <= 0:
        return "NO ACQUISITIONS"
    return ACT_NOW if status == "FREEAGENT" else CLAIM_EARLY


def value_drop(roster: list, fa, periods: list[int], now_by_period: dict, ros_from: int, repl):
    """(Move for him vs our best drop, beats our drop?). Same bar as the scout's worth list.

    If he can't help this matchup at all, the drop shown is our CHEAPEST one (least ROS over
    replacement), and only a real per-game upgrade on projection AND form counts as beating it.
    """
    from agents.waiver_scout import MIN_GP, Move, evaluate, form_move, over_replacement, ros_value, worth
    moves = evaluate(roster, [fa], periods, now_by_period, ros_from, repl=repl)
    if moves:
        m = moves[0]
    else:
        def cost(d):
            return over_replacement(d, ros_value(d, ros_from), repl.level(d, {fa.name})[0])
        d = min(roster, key=lambda x: (cost(x), x.fp))
        ra, rd = repl.level(fa), repl.level(d, {fa.name})
        m = Move(fa, d, 0.0, 0, ros_value(fa, ros_from), ros_value(d, ros_from),
                 share_add=fa.availability, share_drop=d.availability, repl_add=ra[0], repl_drop=rd[0], repl_add_name=ra[1], repl_drop_name=rd[1])
    gp = fa.view.gp if fa.view is not None else 0
    beats = gp >= MIN_GP and worth(m, form_move(roster, m, periods, now_by_period, ros_from, repl))
    return m, beats


def drop_text(a: DropAlert) -> str:
    head = {ACT_NOW: "**ACT NOW**: ", CLAIM_EARLY: "**CLAIM EARLY**: "}.get(a.verdict, "")
    line = f"{head}{a.team} dropped {a.player}"
    if a.status == "ONTEAM":
        return line + " (already picked up again)."
    if a.status == "FREEAGENT":
        line += (f" (free agent now; rosters are locked, so an add counts from {a.counts_from:%a %b %d})" if a.counts_from else
                 " (free agent now, immediate add)")
    elif a.status == "WAIVERS":
        when = f"clears {a.clears:%a %H:%M} {tz_label()}" if a.clears else "on waivers"
        rank = f"; we're #{a.waiver_rank} of {a.teams} in waiver order (1 = first claim)" if a.waiver_rank else ""
        line += f" ({when}{rank})"
    m = a.move
    if a.value:
        line += f". {a.value}"
    elif m is not None:
        line += (f". Value over replacement {m.vor_add:.0f} ROS FP; our cheapest drop {m.drop.name} costs "
                 f"{m.drop_cost:.0f}. This week {m.week_gain:+.1f} FP, ROS {m.ros_delta:+.0f}")
    if a.verdict == "BLOCKED":
        line += ". Beats our drop, but the IR roster lock blocks adds until a healthy IR player is activated"
    elif a.verdict == "NO ACQUISITIONS":
        line += ". Beats our drop, but no acquisitions are left this matchup"
    elif a.verdict == "watch" and m is not None:
        line += ". Doesn't beat our drop"
    if a.note:
        line += f". {a.note}"
    if a.proposal is not None:
        by = f", by {a.proposal.closes_at:%a %H:%M}" if a.proposal.closes_at else ""
        line += f". Proposal `{a.proposal.id}`{by} (`python scripts/decide.py {a.proposal.id} approve`)"
    return line + "."


# ---------------- top-5 race (projected matchup totals) ----------------

def save_week_totals(week, now: datetime, cache_dir: Path = CACHE, by: str | None = None) -> None:
    """`by` = whose projection it is ("engine", None = the older one): two of them can't be compared."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    data = {"matchup": week.matchup, "by": by, "saved": now.isoformat(timespec="seconds"), "me": week.me.team_name,
            "totals": {t.team_name: round(now_pts + rest, 1) for t, now_pts, rest in week.ranked}}
    (cache_dir / TOTALS_FILE).write_text(json.dumps(data, indent=1), encoding="utf-8")


def load_week_totals(matchup: int, cache_dir: Path = CACHE, by: str | None = None) -> dict | None:
    f = cache_dir / TOTALS_FILE
    if not f.exists():
        return None
    d = json.loads(f.read_text(encoding="utf-8"))
    return d if d.get("matchup") == matchup and d.get("by") == by else None


def race(totals: dict[str, float], team: str, top_n: int | None = None) -> tuple[int, float]:
    """(rank, gap): margin over #(n+1) if inside the top n, else the gap to #n (negative)."""
    top_n = current().top_n_bonus if top_n is None else top_n
    order = sorted(totals, key=lambda t: -totals[t])
    r = order.index(team) + 1
    other = order[top_n] if r <= top_n else order[top_n - 1]
    return r, totals[team] - totals[other]


def top5_lines(before: dict[str, float] | None, after: dict[str, float], me: str, teams) -> list[str]:
    """A trade's effect on the weekly top-N race (league settings); [] when the league has no top-N bonus."""
    n = current().top_n_bonus
    if not n or len(after) <= n:
        return []
    if not before:
        r, g = race(after, me)
        return [f"Top-{n} race now: we project #{r} ({g:+.0f}); no earlier projection saved to compare."]
    out = []
    (r0, g0), (r1, g1) = race(before, me), race(after, me)
    out.append(f"Top-{n} race: we were #{r0} ({g0:+.0f}), now #{r1} ({g1:+.0f})")
    for t in sorted(teams):
        if t in before and t in after:
            out.append(f"{t}: projected {before[t]:.0f} -> {after[t]:.0f} ({after[t] - before[t]:+.0f}), "
                       f"#{race(before, t)[0]} -> #{race(after, t)[0]}")
    return out


# ---------------- alert proposals (their own sidecar, merged by id) ----------------

def append_alert_proposals(props: list, now: datetime, reports_dir: Path | None = None) -> Path | None:
    """Merge into reports/YYYY-MM-DD.alerts.proposals.json (the daily run never rewrites this file)."""
    from agents.orchestrator import REPORTS
    if not props:
        return None
    reports_dir = reports_dir or REPORTS
    reports_dir.mkdir(parents=True, exist_ok=True)
    f = reports_dir / f"{now:%Y-%m-%d}.alerts.proposals.json"
    old = json.loads(f.read_text(encoding="utf-8")).get("proposals", []) if f.exists() else []
    by_id = {d["id"]: d for d in old}
    for p in props:
        by_id[p.id] = p.to_dict()
    f.write_text(json.dumps({"generated": now.isoformat(), "proposals": list(by_id.values())}, indent=2,
                            default=str), encoding="utf-8")
    return f


# ---------------- live poll ----------------

@dataclass
class PollResult:
    seeded: bool = False
    new: int = 0
    messages: list[str] = field(default_factory=list)   # one Discord message each
    proposals: list = field(default_factory=list)
    rerun: str | None = None       # a re-run was requested (our player's status changed)
    starter: object | None = None  # engine/starters.StarterAlert among the messages (agents/orchestrator.mark_alerted)


class _Live:
    """ESPN state for assessing drops, fetched lazily once per poll (only when a drop needs it)."""

    def __init__(self, league, me, year: int, now: datetime):
        self.league, self.me, self.year, self.now = league, me, year, now
        self._ready = False

    def load(self):
        if self._ready:
            return self
        from agents import adjustments
        from agents.lineup_optimizer import healthy_on_ir
        from agents.waiver_scout import (Replacement, acquisition_budget, asset_from_player, fetch_pool,
                                         matchup_periods, roster_assets)
        from core.timing import decision_window, roster_window
        adjustments.load_cached(self.now)   # the daily run's availability / role / rest (no requests)
        lg = self.league
        self.win = roster_window(lg, decision_window(lg, self.now))
        self.periods, self.now_by_period, self.ros_from = matchup_periods(lg, self.win, self.now)
        self.roster = roster_assets(self.me, self.year)
        pool = [asset_from_player(p, self.year, status) for p, status, _ in fetch_pool(lg)]
        self.repl = Replacement.from_pool(pool, self.ros_from)
        used, limit = acquisition_budget(lg, self.me)
        self.acq_left = limit - used
        self.blocked = bool(healthy_on_ir(self.me, self.year))
        raw = lg.espn_request.league_get(params={"view": "mTeam"})["teams"]
        self.teams = len(raw)
        self.waiver_rank = next((t.get("waiverRank") for t in raw if t["id"] == self.me.team_id), None)
        self._ready = True
        return self


def assess_drop(live: _Live, tx) -> DropAlert:
    from agents.waiver_scout import add_drop_move, asset_from_player, fetch_players_by_id, first_period_after
    from core.proposal import Proposal
    from core.timing import roster_deadline

    got = fetch_players_by_id(live.league, [tx.player_id]) if tx.player_id else []
    if not got:
        return DropAlert(tx.team, tx.player, "UNKNOWN", note="ESPN returned no status for him")
    player, status, clears = got[0]
    a = DropAlert(tx.team, tx.player, status, clears if status == "WAIVERS" else None)
    if status == "ONTEAM":
        a.verdict = "gone"
        return a
    L = live.load()
    a.waiver_rank, a.teams = L.waiver_rank, L.teams
    a.counts_from = L.win.closes_at if L.win.rosters_locked else None
    today = L.league.scoringPeriodId
    avail = first_period_after(L.league, clears, today) if status == "WAIVERS" and clears else (
        L.periods[0] if L.periods else L.win.target_period)
    fa = asset_from_player(player, L.year, status, avail)
    fa.clears = a.clears
    a.move, a.beats = value_drop(L.roster, fa, L.periods, L.now_by_period, L.ros_from, L.repl)
    a.verdict = verdict(status, a.beats, L.blocked, L.acq_left)
    if a.verdict in (ACT_NOW, CLAIM_EARLY):
        m = a.move
        waiver = status == "WAIVERS" and a.clears is not None
        from agents.waiver_scout import playable
        days = [p for p in L.periods if playable(fa, p, L.now_by_period)]
        closes = a.clears if waiver else roster_deadline(L.league, days[0], fa.games[days[0]]) if days else L.win.closes_at
        a.proposal = Proposal(
            kind="add_drop",
            move=add_drop_move(fa, m.drop.name, m.drop.player_id, waiver, L.win, closes),
            title=f"ADD {fa.name}, DROP {m.drop.name}",
            why=f"{tx.team} dropped him {tx.when:%a %H:%M}. Expected {fa.fp:.1f} FP/G vs {m.drop.fp:.1f} for "
                f"{m.drop.name}; value over replacement {m.vor_add:.0f} vs drop cost {m.drop_cost:.0f}.",
            week_fp=round(m.week_gain, 1), ros_fp=round(m.ros_delta),
            give_up=f"{m.drop.name} (ROS cost {m.drop_cost:.0f} FP over replacement). Uses 1 of {L.acq_left} "
                    f"acquisitions left.",
            closes_at=closes,
            how=(f"Waiver claim, clears {a.clears:%a %b %d %H:%M} {tz_label()}; we're #{a.waiver_rank} of {a.teams} in "
                 f"waiver order." if waiver else "Free-agent add (immediate), in the ESPN app."),
            checks=drop_checks(L, fa.player_id, m.drop.player_id),
        )
    return a


def drop_checks(L: "_Live", add_id: int | None, drop_id: int | None) -> list[str]:
    """Game-log + news double-check (ESPN + RotoWire + NBC) for the add and the drop: one player_info call."""
    from agents.news_monitor import check_lines
    ids = [i for i in (add_id, drop_id) if i is not None]
    try:
        got = L.league.player_info(playerId=ids, include_news=True) if ids else []
    except Exception as e:  # noqa: BLE001
        return [f"Couldn't fetch game logs/news ({type(e).__name__}). Run scripts/player_check.py before acting."]
    info = {p.playerId: p for p in (got if isinstance(got, list) else [got] if got else [])}
    out = []
    for who, pid in (("Add", add_id), ("Drop", drop_id)):
        if pid in info:
            out += [f"[{who}] {line}" for line in check_lines(info[pid], L.year, L.win.stats_final_through, L.now)]
    return out or ["No game log/news returned. Run scripts/player_check.py before acting."]


def assess_trades(league, me, year: int, now: datetime, trades, cache_dir: Path, engine=None) -> list[str]:
    """Watcher flags + top-5 race effect for new trades, valued by `engine` (engine/alerts.Live); None: the older agents."""
    from agents.league_watcher import (fetch_transactions, group_trades, matchup_start, player_values,
                                       standings_table, trade_flags, unrostered_values, week_projection,
                                       weekly_scores)
    from agents.trade_analyst import assess_completed, league_contexts
    from core.timing import decision_window, roster_window

    win = decision_window(league, now)
    race = engine.race() if engine is not None and current().engine_sections else None
    by = "engine" if race is not None else None
    week = race.projection if race is not None else week_projection(league, me, year, win, now)
    before = load_week_totals(week.matchup, cache_dir, by)
    after = {t.team_name: now_pts + rest for t, now_pts, rest in week.ranked}
    raw = league.espn_request.league_get(params={"view": "mMatchup"}).get("schedule", [])
    table = standings_table(league.teams, weekly_scores(raw, league.currentMatchupPeriod))
    ranks = {r.team: i for i, r in enumerate(table, 1)}
    txs = fetch_transactions(league, size=50)
    all_trades = group_trades(fetch_transactions(league, size=100, types=(244,)))
    traded = {p for tr in trades for _, _, p in tr.moves}
    if race is not None:
        values = race.values(traded)
    else:
        values = player_values(league, year, week.periods, league.scoringPeriodId)
        values |= unrostered_values(league, year, week.periods, traded - set(values))
    if engine is not None:
        assess = engine.assess
    else:
        ctx = league_contexts(league, year, roster_window(league, win), now)[0]
        assess = lambda tr: assess_completed(ctx, tr)       # noqa: E731
    by_name = {t.team_name: t for t in league.teams}
    msgs = []
    for tr in trades:
        fl = trade_flags(tr, values, all_trades, txs, ranks, week, by_name, matchup_start(league),
                         assess(tr))
        lines = [f"**Trade**: {tr.describe()}"]
        lines += [f"!! {f}" for f in fl] or ["Watcher: nothing flagged."]
        lines += top5_lines(before and before["totals"], after, me.team_name, tr.teams)
        msgs.append("\n".join(lines))
    save_week_totals(week, now, cache_dir, by)
    return msgs


def poll_news(league, me, now: datetime, cache_dir: Path = CACHE, told=()) -> tuple[str | None, str | None]:
    """Urgent news + team changes for us and our opponent. Fetches the web feeds only: ESPN's news costs one request per
    player, too many for a 5-min poll; the engine's digest (engine/digest.py) also reads what the runs and the starter check
    have stored of it, the older one is its fallback. `told` = (player id, status, game day) this poll's starter alert says.
    Returns (Discord message, re-run reason): our players' status changes ask for a re-run (news_digest.status_actions)."""
    from agents import web_news
    from agents.news_digest import alert_text, opponent, run_news, status_actions
    web_news.activate(now, cache_dir=cache_dir)
    d, opp = None, opponent(league, me, cache_dir)
    if current().engine_posts and current().engine_sections:
        try:
            d, msg = _engine_news(league, me, opp, now, cache_dir, told)
        except Exception as e:  # noqa: BLE001 - the news must still go out
            print(f"{now:%H:%M} the engine's news digest failed ({type(e).__name__}): the older one takes over")
            traceback.print_exc()
    engine = d is not None
    if not engine:
        d = run_news(league, me, opp, [], now, "alerts", cache_dir, espn_news=False)
        msg = alert_text(d)
    for e in d.errors:
        print(f"{now:%H:%M} {e}")
    if d.seeded:
        print(f"{now:%H:%M} news: first run, recorded the current items, nothing posted.")
    ir_ids = {p.playerId for p in me.roster if p.lineupSlot == "IR"}
    loud, reason = status_actions(d.status, d.groups, ir_ids, current().ir_slots, engine)
    if loud:
        msg = "\n".join(loud) + ("\n" + msg if msg else "")
    return msg, reason


def _engine_news(league, me, opp, now: datetime, cache_dir: Path, told):
    from core.schedule import period_date
    from core.timing import decision_window
    from engine import digest, store
    day = period_date(league, decision_window(league, now).target_period).isoformat()
    with store.opened() as con:
        d = digest.run(con, league, me, opp, [], now, "alerts", day, cache_dir, told=told)
    return d, digest.alert_text(d)


def _by_engine(new, old, engine):
    """`new()` when the engine is on, else (or when it fails, and then saying so) `old()`: a DropAlert or a list of
    messages."""
    if engine is None:
        return old()
    try:
        return new()
    except Exception as e:  # noqa: BLE001 - the alert must still go out
        traceback.print_exc()
        out, said = old(), f"The new engine failed ({type(e).__name__}): this is the older valuation"
        if isinstance(out, DropAlert):
            out.note = f"{out.note}. {said}" if out.note else said
            return out
        return [f"{m}\n{said}." for m in out]


def poll(league, me, year: int, now: datetime, cache_dir: Path = CACHE, reports_dir: Path | None = None,
         refresh=None, news: bool = True, time_left=None) -> PollResult:
    """One poll. `refresh()` returns a fresh (league, me) when there is something new to assess
    (espn-api loads rosters once at League creation, so a long-running loop needs it). `time_left()` = seconds the
    scheduled task still has: the engine isn't started with less than ENGINE_NEEDS_S."""
    from agents.league_watcher import fetch_transactions, group_trades

    seen = load_seen(cache_dir)
    txs = fetch_transactions(league, size=50)
    new, ids = split_new(txs, seen)
    res = PollResult(seeded=seen is None, new=len(new))
    if new and refresh is not None:
        league, me = refresh()                       # fresh rosters + player names, then re-read
        new, ids = split_new(fetch_transactions(league, size=50), seen)
        res.new = len(new)
    new = [t for t in new if me.team_id not in (t.team_id, t.to_id)]   # our own moves: action tracking
    live = _Live(league, me, year, now)
    enough = time_left is None or time_left() >= ENGINE_NEEDS_S
    if current().engine_posts and enough:
        try:
            from engine import starters
            hurt = starters.check(league, me, now, cache_dir, refresh)
            if hurt is not None:
                res.messages.append(hurt.text)
                res.proposals += hurt.proposals
                res.starter = hurt
        except Exception as e:  # noqa: BLE001 - the league's moves must still go out
            print(f"{now:%H:%M} starter check failed ({type(e).__name__})")
            traceback.print_exc()
    engine = None
    if new and current().engine_posts and enough:
        from engine.alerts import Live
        engine = Live(league, me, now)
    from agents.league_watcher import verb
    plain = []
    for t in new:
        if t.action in ("FA ADDED", "WAIVER ADDED"):
            plain.append(f"{t.team} {verb(t)} {t.player} ({t.when:%a %H:%M})")
        elif t.action == "DROPPED":
            try:
                a = _by_engine(lambda: engine.drop(t), lambda: assess_drop(live, t), engine)
            except Exception as e:  # noqa: BLE001 - one bad item must not stall the feed
                plain.append(f"{t.team} dropped {t.player} ({t.when:%a %H:%M}); couldn't assess ({type(e).__name__})")
                continue
            if a.proposal is not None:
                res.proposals.append(a.proposal)
            (res.messages if a.verdict in (ACT_NOW, CLAIM_EARLY) else plain).append(drop_text(a))
    trades = group_trades([t for t in new if t.action == "TRADED"])
    if trades:
        try:
            args = (league, me, year, now, trades, cache_dir)
            res.messages += _by_engine(lambda: assess_trades(*args, engine=engine), lambda: assess_trades(*args), engine)
        except Exception as e:  # noqa: BLE001
            res.messages += [f"**Trade**: {tr.describe()} (couldn't assess: {type(e).__name__})" for tr in trades]
    if plain:
        res.messages.insert(0, "League moves:\n" + "\n".join(f"- {x}" for x in plain))
    if news:
        try:
            msg, reason = poll_news(league, me, now, cache_dir, told=res.starter.statuses if res.starter else ())
            if msg:
                res.messages.append(msg)
            if reason:
                from core.run_schedule import set_recompute_pending
                set_recompute_pending(now, cache_dir, reason)   # the game-night due check re-runs within ~5 min
                res.rerun = reason
        except Exception as e:  # noqa: BLE001 - news must never stall the transaction alerts
            print(f"{now:%H:%M} news check failed ({type(e).__name__})")
    append_alert_proposals(res.proposals, now, reports_dir)
    save_seen(ids, now, cache_dir)   # after assessing: a crash mid-poll retries these next time
    return res
