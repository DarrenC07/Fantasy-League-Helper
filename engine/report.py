"""One full run of the engine: the daily report, the game-night runs and the re-run after a move all come from `run()`.
Read-only: it proposes, never moves. engine/posts.py turns an `EngineReport` into the Discord text and the report file.

The switches (league.toml, core/league_settings.py): `official_report` lets the lineup read the NBA's report,
`absence_curve` puts the measured absence curve into every P(plays) for days ahead, `engine_sections` takes the matchup
projection, the news digest and the league section from the engine (off: from the older agents, `older_sections`). Add/drops, IR moves and trades read
the news only; a move that names a player the official report has OUT or DOUBTFUL says so in its checks, at the same value.

Two windows (core/timing.py): `win` for the lineup, whose players lock one by one at their own tips, and `roster_win` for
add/drops, IR moves and trades, which lock for everyone at the day's first tip and are for the next game day from then on.

Lineup, add/drops and IR moves are the run: if they fail, it fails, and the caller falls back to the older agents
(agents/orchestrator.run_daily). The plan for players still OUT on IR, trades, the matchup projection (engine/week.py), the
news digest and the league section are extras: one that fails is named in `notes`.
"""
from dataclasses import dataclass, field
from datetime import datetime

from core.league_settings import current
from core.proposal import Proposal
from core.run_schedule import recheck_runs
from core.timing import decision_window, roster_window
from engine import lineup as lineups
from engine import live, moves, official, store, week
from engine import trades as trading
from engine.news_tags import NEWS_RATE


@dataclass
class EngineReport:
    now: datetime
    team_name: str
    win: object                         # core.timing.Window
    injuries: live.Injuries
    lineup: lineups.LineupPlan
    moves: moves.MovesPlan
    ir_plans: list[moves.Move]          # what to do when ESPN clears the players still OUT on IR
    trades: trading.TradePlan | None = None
    week: object = None                 # agents.league_watcher.WeekProjection
    news: object = None                 # agents.news_digest.NewsDigest, made by engine/digest.py
    watch: object = None                # agents.league_watcher.WatchReport
    proposals: list[Proposal] = field(default_factory=list)     # lineup, IR moves, add/drops, then trades
    notes: list[str] = field(default_factory=list)              # sources and parts that failed
    tracking: object = None             # agents.action_tracker.TrackReport from just before this run
    matchup: int = 0                    # the matchup being played
    roster_win: object = None           # core.timing.roster_window: the window of the roster moves (None = `win`)

    @property
    def rosters_locked(self) -> bool:
        """The day's first game has tipped: the roster moves here are for a later day than the lineup."""
        return self.roster_win is not None and self.roster_win.rosters_locked

    @property
    def actions(self) -> list[Proposal]:
        """What the post proposes: everything but the trades, which stay in the report as a fairness check."""
        return [p for p in self.proposals if p.kind != "trade"]

    @property
    def next_check(self) -> datetime | None:
        """The next planned re-check of the day the lineup is for."""
        return next((r.at for r in recheck_runs(self.win.target_slate) if r.at > self.now), None)


def run(league, me, year: int, now: datetime | None = None, get=None) -> EngineReport:
    from agents import web_news
    from agents.news_digest import opponent
    from agents.orchestrator import drop_expired
    now, s, notes = now or datetime.now(), current(), []

    def extra(what: str, f, *args, **kw):
        try:
            return f(*args, **kw)
        except Exception as e:  # noqa: BLE001 - never worth the lineup and the moves
            notes.append(f"{what} failed ({type(e).__name__}).")
            print(f"{what} failed ({type(e).__name__}: {e})")
            return None

    win = decision_window(league, now)
    roster_win = roster_window(league, win)
    tonight, later, stale = live.rosters(league, win)
    notes += [stale] if stale else []
    mine = live.our_team(later, me)
    opp = extra("Looking up the opponent", opponent, league, me)
    opp = live.our_team(later, opp) if opp is not None else None
    free = moves.fetch_pool(league)
    ours = [p.playerId for t in (mine, opp) if t is not None for p in t.roster]
    with store.opened() as con:
        inj = live.gather(con, league, now, win.target_slate.first_tip, ours, report=s.official_report, get=get,
                          pause=official.PAUSE_S)
        same, day = live.models(con, win)
        plan = lineups.plan_live(con, tonight, live.our_team(tonight, me), win, now, news=inj.tonight(day), **same)
        mv = moves.plan_live(con, later, mine, roster_win, now, pool_raw=free, headlines=inj.news, **same)
        deals = extra("The trade check", trading.plan_live, con, later, mine, roster_win, now, pool_raw=free, headlines=inj.news,
                      **same)
        race = extra("The matchup projection", matchup, con, league, later, me, win, now, inj, same) if s.engine_sections else None
        todo = mv.proposals()
        news = trading.latest_news(con, {pid for p in todo for pid in players_in(p)}, now)
    cleared = extra("The plan for players still OUT on IR", moves.when_cleared, mv.board, mv.ros_w, same["table"]) or []
    out = EngineReport(now, me.team_name, win, inj, plan, mv, cleared, deals, matchup=league.currentMatchupPeriod,
                       roster_win=roster_win)
    for p in todo:
        p.checks += [f"[News] {name}: {news[pid]}" for pid, name in players_in(p).items() if pid in news]
    out.proposals, expired = drop_expired([p for p in [plan.proposal()] if p] + todo
                                          + (deals.proposals() if deals else []), now)
    for p in expired:   # safety net: a move whose deadline has passed is never sent
        print(f"dropped expired proposal {p.id} ({p.title}): deadline {p.closes_at:%a %H:%M} already passed")
    add_checks(out)

    extra("The web news", web_news.activate, now)
    market = getattr(deals, "market", None)
    assess = (lambda tr: trading.completed(market, deals.names, tr)) if market else None
    if s.engine_sections:
        out.news = extra("The news digest", digest, later, mine, opp, mv, now, free, plan.day)
    else:
        older_sections(out, extra, league, later, mine, opp, year, free, assess)
    if race is not None:
        out.week = race.projection
        out.watch = extra("The league section", league_watch, league, me, year, now, race, assess=assess)
    out.notes = inj.problems + notes
    return out


PLAYER_KEYS = (("add_id", "add"), ("drop_id", "drop"), ("activate_id", "activate"), ("to_ir_id", "to_ir"))


def players_in(p: Proposal) -> dict[int, str]:
    """{player id: name} of the players a roster move or a trade names (a lineup carries its own statuses)."""
    m = p.move
    out = {m[i]: m[n] for i, n in PLAYER_KEYS if m.get(i) is not None}
    for ids, names in (("give_ids", "give"), ("get_ids", "get")):
        out |= dict(zip(m.get(ids) or [], m.get(names) or []))
    return out


def report_checks(p: Proposal, plan: moves.MovesPlan, inj: live.Injuries) -> list[str]:
    """A line for each player in the move whom the official report has OUT or DOUBTFUL. The value stays as it is."""
    out = []
    for pid, name in players_in(p).items():
        if hit := inj.ruled_out(pid, plan.days):
            day, status = hit
            look = plan.board.outlooks.get(day, {}).get(pid)
            counted = look is not None and look.p <= NEWS_RATE["DOUBTFUL"]       # ESPN's tag or the news has it too
            out.append(f"The official injury report ({inj.report_at:%a %H:%M}) has {name} {status} for "
                       f"{datetime.fromisoformat(day):%a %b %d}." + ("" if counted else " This move's value doesn't count that."))
    return out


def add_checks(r: EngineReport) -> None:
    """What the proposals don't know about each other or can't count yet, as check lines."""
    dropped = {}
    for p in r.proposals:
        p.checks[:0] = report_checks(p, r.moves, r.injuries)
        if p.kind in ("add_drop", "ir") and p.move.get("drop") and not r.rosters_locked:    # locked: he still plays tonight
            tip = r.lineup.tips.get(p.move["drop_id"])
            if not (p.move.get("via") == "waivers" and tip and p.closes_at and p.closes_at > tip):  # else he plays first
                dropped.setdefault(p.move["drop"], p.id)
    for p in r.proposals:
        if p.kind == "lineup":
            p.checks += [f"{n} is also the drop in `{dropped[n]}`: if you make that move, do it first and wait for the new "
                         "lineup (it follows within 5 minutes)."
                         for n, _, to in p.move["changes"] if to != "BE" and n in dropped]


# ---------------- extras ----------------

def matchup(con, league, later, me, win, now: datetime, inj: live.Injuries, models: dict) -> week.Race:
    """Every team's projected matchup total (our score against the opponent's and the weekly top-N race), saved for the
    alerts' before / after of a trade."""
    from agents.live_alerts import save_week_totals
    race = week.project(con, league, later, me, win, now, inj, **models)
    save_week_totals(race.projection, now, by="engine")
    return race


def digest(league, me, opp, mv: moves.MovesPlan, now: datetime, free: list, day: str):
    """News since the last report on our players, the opponent's and the free agents worth most to us."""
    from agents.news_digest import TOP_FA, save_watch
    from engine import digest as desk
    fas = [(m.add.player_id, m.add.name) for m in mv.result.best_by_add[:TOP_FA]]
    save_watch(league.currentMatchupPeriod, opp, fas, now)          # the alert poll's opponent
    with store.opened() as con:
        return desk.run(con, league, me, opp, fas, now, "report", day, free=[p for p, *_ in free])


def league_watch(league, me, year: int, now: datetime, race: week.Race, assess=None):
    """Standings, the other teams' moves and what looks suspicious among them, on the engine's values."""
    from agents.league_watcher import run_watch
    return run_watch(league, me, year, now, race.projection, assess=assess, values=race.values)


def older_sections(out: EngineReport, extra, league, later, mine, opp, year: int, free: list, assess) -> None:
    """The same three sections from the older agents (`engine_sections` off)."""
    from agents import adjustments
    from agents.league_watcher import run_watch, week_projection
    from agents.live_alerts import save_week_totals
    from agents.news_digest import TOP_FA, run_news, save_watch
    now, win = out.now, out.win
    scored = later if win.phase == "stats_final" else league       # until then, tonight's starters still score
    me = live.our_team(scored, mine)

    def projection():
        adjustments.activate(scored, win, now, free)
        wk = week_projection(scored, me, year, win, now)
        save_week_totals(wk, now)
        return wk

    def news():
        fas = [(m.add.player_id, m.add.name) for m in out.moves.result.best_by_add[:TOP_FA]]
        save_watch(later.currentMatchupPeriod, opp, fas, now)
        return run_news(later, mine, opp, fas, now, "report")
    out.week = extra("The matchup projection", projection)
    out.news = extra("The news digest", news)
    out.watch = extra("The league section", run_watch, scored, me, year, now, out.week, assess=assess)
