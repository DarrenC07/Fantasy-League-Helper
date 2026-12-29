"""Add/drop replay: past weeks re-decided by the move engine (engine/moves.py), scored on what actually happened.

For each team-week (Monday to Sunday) three roster paths start from the team's roster on Monday:
- hold: that roster, unchanged all week (the "no moves" reference);
- actual: the rosters the manager actually had each day (fantasy_lineups; IR slots excluded). Team-weeks with a
  trade are left out (trades are phase F);
- engine: each day, before the first tip, the engine evaluates its own current roster (starting from Monday's)
  against that day's free-agent pool and makes its best move if it scores above the bar (at most one add per
  day, the league's per-period acquisition limit). Its rosters carry through the week.
The manager's IR moves are mirrored on every path (`_follow_ir`). When a mirrored activation leaves a path over the
active cap, it drops someone the way the league would make it: engine/moves.forced_drop (lowest long-run value,
unprotected), one rule for the hold, engine and scripted paths (`TeamWeek.forced`). A player the engine itself sent to
IR stays there, whatever slot the manager has him in, until he is healthy: his tag says so or, on a day with no
recorded tag, he played his team's last game.
Every path is scored with the hindsight-best lineup each day on actual box scores (managers set near-best lineups;
the lineup replay measures that part separately), so the comparison isolates roster moves:
- week gain = path FP - hold FP over the week's days;
- ROS gain = the end-of-week roster held over the next ROS_DAYS days, minus the hold roster's (truncated at
  `limit_day`: never past the evaluation split, so validation never reads holdout outcomes).
Intervals: 90% bootstrap, team-weeks resampled.

Information before each decision: stats through the day before (History.view), injury tags and return dates only
where the recorder has them (Dec 18 2026 on) or, for policies with `news`, as the headlines had them NEWS_LEAD before
the day's first tip (engine/news_tags, back to opening night), the pool = players on no fantasy roster the day before (players
dropped the day before are on waivers: they count from the next day). The pool's later claims by other teams are
ignored (a small optimism for the engine; the actual path faces them).
"""
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import fmean

import numpy as np
from espn_api.basketball.constant import POSITION_MAP

from engine import store
from engine.availability import StreakTable, absence_streak, recently_tagged
from engine.backtest import MODELS, _draws
from engine.history import History, day_before
from engine.lineup import Cand, optimize
from engine.injuries import InjuryTags
from engine.news_tags import NewsTags
from engine.moves import IR_TAGS, ROS_WEIGHTS, Asset, Board, evaluate, fill_board, forced_drop, ros_weight
from engine.replay import NEWS_LEAD, _eligible, _period_days, _team_on_or_after, starter_slots

ROS_DAYS = 14
POOL_SIZE = 60                 # pool players (by season FP/G, 3+ games) the engine looks at each day
BOOT_SEED = 13
HOLD = "hold"                  # the "no moves" path
TRADE_TYPES = (244,)
DROP_TYPES = (179, 181, 239)

SCHEMA = """
CREATE TABLE IF NOT EXISTS move_replays (
    mr_id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT, label TEXT, policy TEXT, params TEXT, part TEXT, season INTEGER, weeks TEXT, teams TEXT,
    n_team_weeks INTEGER, metrics TEXT, note TEXT
);
"""


@dataclass(frozen=True)
class MovePolicy:
    name: str
    ros_w: float | None = None         # None: by standings (engine/moves.ros_weight); else fixed
    min_score: float = 0.0
    drop_w: float = 1.0
    repl_rank: int = 1
    ros_mode: str = "vor"
    min_edge: float = 0.0
    form_cap: bool = False
    ros_team_out: bool = True
    model: str = "engine"
    news: bool = False                 # injury status, timelines and tonight's absences from the news headlines
    official: bool = False             # with news: the NBA's official injury report too (engine/injuries)
    curve: bool = False                # return dates are the earliest ones: the absence curve goes on from there

    @property
    def source(self):
        """Where injury status comes from: "" the recorder only, False the news too, True the official report too."""
        return self.official if self.news else ""

    def params(self) -> dict:
        extra = {k: True for k in ("news", "official", "curve") if getattr(self, k)}
        return {**extra, "ros_w": self.ros_w, "min_score": self.min_score, "drop_w": self.drop_w, "repl_rank": self.repl_rank,
                "ros_mode": self.ros_mode, "min_edge": self.min_edge, "form_cap": self.form_cap,
                "ros_team_out": self.ros_team_out, "model": self.model}


POLICIES = {
    "moves": MovePolicy("moves", min_score=20.0),             # the live default (engine/moves.MIN_SCORE)
    "moves_bar0": MovePolicy("moves_bar0", min_score=0.0),
    "moves_bar10": MovePolicy("moves_bar10", min_score=10.0),
    "moves_bar30": MovePolicy("moves_bar30", min_score=30.0),
    "moves_symdrop": MovePolicy("moves_symdrop", min_score=20.0, drop_w=0.25),
    "moves_w15": MovePolicy("moves_w15", min_score=20.0, ros_w=0.15),
    "moves_w40": MovePolicy("moves_w40", min_score=20.0, ros_w=0.40),
    "moves_r3": MovePolicy("moves_r3", min_score=20.0, repl_rank=3),
    "moves_news": MovePolicy("moves_news", min_score=20.0, news=True),
    "moves_official": MovePolicy("moves_official", min_score=20.0, news=True, official=True),
    "moves_curve": MovePolicy("moves_curve", min_score=20.0, news=True, curve=True),
    "moves_official_curve": MovePolicy("moves_official_curve", min_score=20.0, news=True, official=True, curve=True),
    "moves_min_news": MovePolicy("moves_min_news", min_score=20.0, model="engine_min", news=True),
}


@dataclass
class TeamWeek:
    season: int
    week: str
    team_id: int
    days: list[str]
    hold_fp: float
    actual_fp: float | None             # None: a trade this week
    actual_ros: float | None
    actual_adds: int
    policy_fp: dict = field(default_factory=dict)       # policy -> week FP of its path
    policy_ros: dict = field(default_factory=dict)      # policy -> ROS gain of its end-of-week roster
    policy_adds: dict = field(default_factory=dict)
    policy_moves: dict = field(default_factory=dict)    # policy -> [(day, add, drop/to_ir, score)]
    ros_days: int = 0
    forced: dict = field(default_factory=dict)          # path -> [(day, player)] dropped to stay within the cap


class Realized:
    """Hindsight-best lineup FP of a set of players on a day, from the box scores."""

    def __init__(self, hist: History, season: int, elig: dict, slots):
        self.slots, self.elig = tuple(slots), elig
        self.fp: dict[tuple[int, str], float] = {}
        self.has_game: set[tuple[int, str]] = set()
        for gs in hist.by_player.values():
            for g in gs:
                if g.season == season:
                    self.has_game.add((g.player_id, g.date))
                    if g.played:
                        self.fp[(g.player_id, g.date)] = self.fp.get((g.player_id, g.date), 0.0) + g.fp
        self._cache: dict = {}

    def day(self, day: str, ids: frozenset) -> float:
        key = (day, ids)
        if key not in self._cache:
            cands = [Cand(p, str(p), self.elig.get(p, frozenset()), self.fp.get((p, day), 0.0), 0.0)
                     for p in ids if (p, day) in self.has_game]
            self._cache[key] = optimize(cands, self.slots, 0.0).ev if cands else 0.0
        return self._cache[key]

    def span(self, days: list[str], ids) -> float:
        ids = frozenset(ids)
        return sum(self.day(d, ids) for d in days)


def standings_points(con, season: int, before_mp: int, top_n: int) -> dict[int, float]:
    """League points per team over matchup periods < before_mp: 1 per H2H win (0.5 tie) + 1 for a top-N week."""
    pts: dict[int, float] = {}
    for mp, h, a, ht, at, win in con.execute(
            "SELECT matchup_period, home_id, away_id, home_total, away_total, winner FROM matchups "
            "WHERE season = ? AND matchup_period < ?", (season, before_mp)):
        pts.setdefault(h, 0.0)
        pts.setdefault(a, 0.0)
        if win == "HOME":
            pts[h] += 1
        elif win == "AWAY":
            pts[a] += 1
        elif win == "TIE":
            pts[h] += 0.5
            pts[a] += 0.5
    if top_n:
        weekly: dict[int, dict[int, float]] = {}
        for mp, team, p in con.execute("SELECT matchup_period, team_id, SUM(points) FROM team_period_points "
                                       "WHERE season = ? AND matchup_period < ? GROUP BY 1, 2", (season, before_mp)):
            weekly.setdefault(mp, {})[team] = p
        for wk in weekly.values():
            for t in sorted(wk, key=lambda t: -wk[t])[:top_n]:
                pts[t] = pts.get(t, 0.0) + 1
    return pts


def replay(con, hist: History, season: int, weeks: list[str], policies: list[MovePolicy],
           teams: list[int] | None = None, limit_day: str | None = None, table: StreakTable | None = None,
           shape: dict | None = None, scripted: dict | None = None, log=None) -> list[TeamWeek]:
    """`scripted` = {path name: {team id: {day: (add id, drop id or None)}}}: fixed move lists replayed the same way
    (the old scout's daily top pick for our team); a scripted move is skipped when the add is already rostered by
    the path, the drop is no longer on it, or it names no drop and the roster is full."""
    shape, scripted = shape or {}, scripted or {}
    slots = starter_slots(con)
    elig = _eligible(con, slots)
    names = {pid: n for pid, n in con.execute("SELECT player_id, name FROM players")}
    period_day = _period_days(con, season)
    day_period = {d: p for p, d in period_day.items()}
    table = table or StreakTable.fit(hist, tuple(s for s in hist.seasons if s < season), curve=True)
    if any(p.curve for p in policies) and not table.ahead:
        raise ValueError("a curve policy needs a table fitted with curve=True")
    tables = {True: table, False: table.plain()}
    default = MovePolicy("default")          # values the forced drops of the hold and scripted paths
    models = {n: MODELS[n]() for n in sorted({p.model for p in policies} | {default.model})}
    rosters: dict[int, dict[int, dict[int, str]]] = {}
    for period, team, pid, sid in con.execute(
            "SELECT period, team_id, player_id, slot_id FROM fantasy_lineups WHERE season = ?", (season,)):
        rosters.setdefault(period, {}).setdefault(team, {})[pid] = POSITION_MAP.get(sid, str(sid))
    all_teams = sorted({t for r in rosters.values() for t in r})
    teams = teams or all_teams
    cap = shape.get("active_cap") or max(sum(1 for s in r.values() if s != "IR") for pr in rosters.values()
                                         for r in pr.values())
    ir_slots = shape.get("ir_slots") or max(sum(1 for s in r.values() if s == "IR") for pr in rosters.values()
                                            for r in pr.values())
    playoff_teams = shape.get("playoff_teams") or len(all_teams) // 2
    top_n = shape.get("top_n_bonus", 0)
    tx = con.execute("SELECT at, type_id, player_id, for_team, from_id, to_id FROM transactions WHERE season = ?",
                     (season,)).fetchall()
    # trade messages carry both teams in from_id / to_id (for_team is empty on them)
    trade_weeks = {(t, _monday(at[:10])) for at, ty, _, *who in tx if ty in TRADE_TYPES for t in who if t}
    drops_on: dict[str, set[int]] = {}
    for at, ty, pid, *_ in tx:
        if ty in DROP_TYPES:
            drops_on.setdefault(at[:10], set()).add(pid)
    real = Realized(hist, season, elig, slots)
    outcomes = hist.outcomes(season)
    status_rows = _returns_by_period(con, season)
    headlines = {o: (InjuryTags if o else NewsTags).load(con) for o in {p.official for p in policies if p.news}}
    season_players = [pid for pid, gs in hist.by_player.items() if any(g.season == season for g in gs)]
    out: list[TeamWeek] = []
    for wk in sorted(set(weeks)):
        fit_view = hist.view(day_before(wk))
        train = [(t, a) for t, a in outcomes if t.week < wk]
        for m in models.values():
            m.fit(fit_view, train)
        days = [d for d in ((date.fromisoformat(wk) + timedelta(days=i)).isoformat() for i in range(7))
                if d in day_period and day_period[d] in rosters]
        if not days:
            continue
        p0 = day_period[days[0]]
        mp = _matchup_period(con, season, p0)
        pts = standings_points(con, season, mp, top_n) if mp else {}
        after = [(date.fromisoformat(days[-1]) + timedelta(days=i)).isoformat() for i in range(1, ROS_DAYS + 1)]
        if limit_day:
            after = [d for d in after if d <= limit_day]
        start = {t: dict(rosters[p0].get(t, {})) for t in teams}
        tws, act_end = {}, {}
        for t in teams:
            if not start[t]:
                continue
            act = None if (t, wk) in trade_weeks else [
                frozenset(p for p, s in rosters[day_period[d]].get(t, {}).items() if s != "IR") for d in days]
            adds = 0
            if act is not None:
                act_end[t] = act[-1]
                prev = set(start[t])
                for d in days[1:]:
                    cur = set(rosters[day_period[d]].get(t, {}))
                    adds += len(cur - prev)
                    prev = cur
            tws[t] = TeamWeek(season, wk, t, days, 0.0, sum(real.day(d, a) for d, a in zip(days, act)) if act else None,
                              None, adds, ros_days=len(after))
        # hold, engine and scripted paths
        path_names = [pol.name for pol in policies] + list(scripted)
        state = {(n, t): dict(start[t]) for n in [HOLD] + path_names for t in tws}
        fp_acc = {k: 0.0 for k in state}
        moved = {k: [] for k in state}
        dropped = {k: set() for k in state}
        own_ir = {k: set() for k in state}          # players the path's own moves put on IR
        for i, d in enumerate(days):
            period = day_period[d]
            view = hist.view(day_before(d))
            prev_rosters = rosters.get(period - 1) or rosters[period]
            on_roster = {p for r in prev_rosters.values() for p in r}
            tags = hist.status.get((season, period), {})
            rets, ofs = status_rows.get(period, ({}, set()))
            cleared = recently_tagged(hist, season, period)
            waivers = drops_on.get(day_before(d), set()) | drops_on.get(d, set())
            pool_ids = _pool(view, season, season_players, on_roster)
            everyone = {p for st in state.values() for p in st} | set(pool_ids)
            teams_now = {p: tm for p in everyone if (tm := _team_on_or_after(hist, p, season, d))}
            known = {"": (tags, rets, None)}            # policy source -> (tags, return dates, news per day)
            if headlines:
                first_tip = min((tg.tip for tm in set(teams_now.values()) for tg in hist.team_sched[(season, tm)]
                                 if tg.date == d), default=d)
                known |= {o: _news_status(src, datetime.fromisoformat(first_tip) - NEWS_LEAD, days[i:], tags, rets)
                          for o, src in headlines.items()}
            assets_by = {n: {p: _asset(p, names, elig, view, season, tg, rt, ofs, d) for p in everyone}
                         for n, (tg, rt, _) in known.items()}
            filled: dict[tuple, Board] = {}

            def board_for(key, pol) -> Board:
                """The path's own roster on the day's outlooks (shared by every path valued the same way)."""
                how = (pol.model, pol.form_cap, pol.ros_team_out, pol.source, pol.curve)
                assets, (k_tags, k_rets, k_news) = assets_by[pol.source], known[pol.source]
                if how not in filled:
                    filled[how] = fill_board(
                        hist, view, models[pol.model], tables[pol.curve], season, d, days[i:], slots,
                        [assets[p] for p in everyone if p not in pool_ids],
                        [_as_pool(assets[p], p in waivers, d) for p in pool_ids], cap, ir_slots, k_tags, k_rets,
                        teams_now, d, cleared, {x: day_period[x] for x in days[i:]}, form_cap=pol.form_cap,
                        ros_team_out=pol.ros_team_out, news=k_news)
                shared = filled[how]
                taken = {p for (pn, _), st in state.items() if pn == key[0] for p in st}
                pool = [a for a in shared.pool if a.player_id not in taken and a.player_id not in dropped[key]]
                return Board(d, days[i:], tuple(slots), [_with_slot(assets[p], s) for p, s in state[key].items()],
                             pool, shared.outlooks, shared.per_game, shared.ros_games, cap, ir_slots)

            def healthy(p, tags) -> bool:
                if tags.get(p) is not None:
                    return tags[p] not in IR_TAGS
                return p in teams_now and absence_streak(view, p, season, teams_now[p])[0] == 0

            def follow_ir(key, pol) -> None:
                back = _follow_ir(state[key], rosters[period].get(key[1], {}), own_ir[key], ir_slots)
                for p in [p for p in own_ir[key] if healthy(p, known[pol.source][0])]:
                    own_ir[key].discard(p)
                    state[key][p] = "BE"
                    back.add(p)
                while _n_active(state[key]) > cap and (out_p := forced_drop(board_for(key, pol), keep=back)):
                    del state[key][out_p.player_id]
                    dropped[key].add(out_p.player_id)
                    tws[key[1]].forced.setdefault(key[0], []).append((d, out_p.player_id))

            for t in tws:
                key = (HOLD, t)
                follow_ir(key, default)
                fp_acc[key] += real.day(d, _active_ids(state[key]))
            for pol in policies:
                for t in tws:
                    key = (pol.name, t)
                    roster = state[key]
                    follow_ir(key, pol)
                    board = board_for(key, pol)
                    pool = board.pool
                    w = pol.ros_w if pol.ros_w is not None else ros_weight(pts, t, playoff_teams)[0]
                    res = evaluate(board, w, pol.min_score, drop_w=pol.drop_w, repl_rank=pol.repl_rank,
                                   ros_mode=pol.ros_mode, min_edge=pol.min_edge)
                    best = res.moves[0] if res.moves else None
                    if best is not None:
                        a = best.add
                        roster[a.player_id] = "BE"
                        for x in (best.drop,):
                            if x:
                                roster.pop(x.player_id, None)
                                dropped[key].add(x.player_id)
                        if best.to_ir:
                            roster[best.to_ir.player_id] = "IR"
                            own_ir[key].add(best.to_ir.player_id)
                        out_p = best.drop or best.to_ir
                        moved[key].append((d, a.player_id, out_p.player_id if out_p else None, round(best.score, 1),
                                           round(best.week_gain, 1), round(best.ros_add, 1),
                                           round(best.drop_cost, 1)))
                    late = {a.player_id: a.available_from for a in pool}
                    act_ids = frozenset(p for p, s in roster.items() if s != "IR"
                                        and late.get(p, "") <= d)
                    fp_acc[key] += real.day(d, act_ids)
            for name, by_team in scripted.items():
                for t in tws:
                    key = (name, t)
                    roster = state[key]
                    follow_ir(key, default)
                    mv = by_team.get(t, {}).get(d)
                    if mv and mv[0] not in roster and (mv[1] in roster if mv[1] is not None
                                                       else _n_active(roster) < cap):
                        roster[mv[0]] = "BE"
                        if mv[1] is not None:
                            roster.pop(mv[1], None)
                        moved[key].append((d, mv[0], mv[1]))
                    fp_acc[key] += real.day(d, _active_ids(roster))
        for t, tw in tws.items():
            hold = _active_ids(state[(HOLD, t)])
            tw.hold_fp = fp_acc[(HOLD, t)]
            if t in act_end:
                tw.actual_ros = real.span(after, act_end[t]) - real.span(after, hold)
            for name in path_names:
                if name in scripted and t not in scripted[name]:
                    continue
                key = (name, t)
                end = _active_ids(state[key])
                tw.policy_fp[name] = fp_acc[key]
                tw.policy_ros[name] = real.span(after, end) - real.span(after, hold)
                tw.policy_adds[name] = len(moved[key])
                tw.policy_moves[name] = moved[key]
            out.append(tw)
        if log:
            log(f"  week {wk}: {len(tws)} team-weeks, engine adds "
                + ", ".join(f"{p.name} {sum(len(moved[(p.name, t)]) for t in tws)}" for p in policies)
                + f"; forced drops on the hold path {sum(len(x.forced.get(HOLD, ())) for x in tws.values())}")
    return out


ENGINE_SINCE = "2026-12-28"        # the day the saved proposals began to come from the engine


def old_scout_picks(reports_dir, period_day: dict[int, str]) -> dict[str, tuple[int, int | None]]:
    """The old scout's top add/drop per day from its saved daily proposal files (reports/<date>.proposals.json,
    ranked best first): {day: (add id, drop id)}. Alert files are left out (intraday re-checks), and so is every file from
    ENGINE_SINCE on: it holds the engine's proposals."""
    from pathlib import Path
    out: dict[str, tuple[int, int | None]] = {}
    for f in sorted(Path(reports_dir).glob("*.proposals.json")):
        if ".alerts." in f.name or f.name[:10] >= ENGINE_SINCE:
            continue
        doc = json.loads(f.read_text(encoding="utf-8"))
        props = doc if isinstance(doc, list) else doc.get("proposals", [])
        for p in props:
            mv = p.get("move", {})
            if p.get("kind") == "add_drop" and mv.get("add_id") and mv.get("period") in period_day:
                out.setdefault(period_day[mv["period"]], (mv["add_id"], mv.get("drop_id")))
                break
    return out


def _active_ids(roster: dict[int, str]) -> frozenset:
    return frozenset(p for p, s in roster.items() if s != "IR")


def _n_active(roster: dict[int, str]) -> int:
    return len(_active_ids(roster))


def _follow_ir(path: dict[int, str], actual: dict[int, str], own: set[int] | None = None,
               ir_slots: int | None = None) -> set[int]:
    """Apply the manager's IR slot changes to a path's roster (players on both): IR moves are not the add/drop
    decision being compared, and a player back from IR should count on every path alike. `own` = players the path put
    on IR itself: the manager's active slot doesn't bring them back; once he uses IR for them too, they follow him.
    A move to IR needs an open slot on the path (`ir_slots`), after the activations. Returns the players it
    activated: the caller makes room for them when the path is over the cap."""
    own = own if own is not None else set()
    back = set()
    for p, s in actual.items():
        if s != "IR" and path.get(p) == "IR" and p not in own:
            path[p] = "BE"
            back.add(p)
    for p, s in actual.items():
        if s == "IR" and p in path:
            own.discard(p)
            if path[p] != "IR" and (ir_slots is None or sum(x == "IR" for x in path.values()) < ir_slots):
                path[p] = "IR"
    return back


def _news_status(headlines: NewsTags, when: datetime, days: list[str], tags: dict, rets: dict):
    """What the headlines published by `when` say, in the shape of a pre-lock snapshot: (injury tag per player, return
    dates, news tags per day). A recorded tag or date, where there is one, wins."""
    news = {d: headlines.day_tags(d, when) for d in days}
    as_tag = {"OUT": "OUT", "DOUBTFUL": "DAY_TO_DAY", "QUESTIONABLE": "DAY_TO_DAY", "PROBABLE": "ACTIVE",
              "AVAILABLE": "ACTIVE"}
    return {**{p: as_tag[t] for p, t in news[days[0]].items() if t in as_tag}, **tags}, \
        {**headlines.returns(when), **rets}, news


def _monday(d: str) -> str:
    x = date.fromisoformat(d)
    return (x - timedelta(days=x.weekday())).isoformat()


def _matchup_period(con, season: int, period: int) -> int | None:
    r = con.execute("SELECT matchup_period FROM team_period_points WHERE season = ? AND period = ? LIMIT 1",
                    (season, period)).fetchone()
    return r[0] if r else None


def _returns_by_period(con, season: int) -> dict[int, tuple[dict, set]]:
    """Per period: (expected return dates, out-for-season players) from that period's pre-lock snapshot."""
    out: dict[int, tuple[dict, set]] = {}
    for snap, period in con.execute("SELECT snap_id, period FROM snapshots WHERE season = ? AND kind = 'pre_lock'",
                                    (season,)):
        rets, ofs = {}, set()
        for pid, ret, o in con.execute("SELECT player_id, expected_return, out_for_season FROM player_status "
                                       "WHERE snap_id = ?", (snap,)):
            if ret:
                rets[pid] = ret[:10]
            if o:
                ofs.add(pid)
        out[period] = (rets, ofs)
    return out


def _pool(view, season: int, season_players: list[int], on_roster: set[int]) -> list[int]:
    """Players on no fantasy roster with 3+ games this season (known at the cut-off), best POOL_SIZE by FP/G."""
    cands = []
    for pid in season_players:
        if pid in on_roster:
            continue
        gs = view.games(pid, season)
        if len(gs) >= 3:
            cands.append((fmean(g.fp for g in gs), pid))
    return [pid for _, pid in sorted(cands, reverse=True)[:POOL_SIZE]]


def _asset(pid, names, elig, view, season, tags, rets, ofs, day) -> Asset:
    gs = view.games(pid, season)
    return Asset(pid, names.get(pid, str(pid)), elig.get(pid, frozenset()), "BE", "ROSTER", day,
                 tags.get(pid), pid in ofs, rets.get(pid), fmean(g.fp for g in gs) if gs else None, len(gs))


def _as_pool(a: Asset, waivers: bool, day: str) -> Asset:
    nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    return Asset(a.player_id, a.name, a.eligible, "FA", "WAIVERS" if waivers else "FREEAGENT",
                 nxt if waivers else day, a.tag, a.out_for_season, a.expected_return, a.fpg, a.gp)


def _with_slot(a: Asset, slot: str) -> Asset:
    return Asset(a.player_id, a.name, a.eligible, slot, "ROSTER", a.available_from, a.tag, a.out_for_season,
                 a.expected_return, a.fpg, a.gp)


# ---------------- metrics ----------------

def metrics(tws: list[TeamWeek], policies: list[str], base: str | None = None, seed: int = BOOT_SEED) -> dict:
    """Per policy and the managers ('actual', team-weeks without trades): week FP gain over holding Monday's roster,
    ROS gain of the end-of-week roster, adds per team-week, gain per add; paired policy - actual on the same
    team-weeks. 90% bootstrap over team-weeks."""
    tws = [t for t in tws if t.actual_fp is not None]
    if not tws:
        return {"n_team_weeks": 0}
    n = len(tws)
    draws = _draws(n, seed)

    def ci(vals) -> dict:
        v = np.asarray(vals, dtype=float)
        boot = draws @ v / n
        lo, hi = np.quantile(boot, [0.05, 0.95])
        return {"v": float(v.mean()), "lo": float(lo), "hi": float(hi)}

    def per_add(gain, adds) -> float | None:
        a = float(np.sum(adds))
        return float(np.sum(gain) / a) if a else None

    tws = [t for t in tws if all(p in t.policy_fp for p in policies)]
    if not tws:
        return {"n_team_weeks": 0}
    n = len(tws)
    draws = _draws(n, seed)
    hold = np.array([t.hold_fp for t in tws])
    act_w = np.array([t.actual_fp for t in tws]) - hold
    act_r = np.array([t.actual_ros for t in tws])
    act_a = np.array([t.actual_adds for t in tws])
    out = {"n_team_weeks": n, "ros_days": max(t.ros_days for t in tws), "policies": {}}
    out["policies"]["actual"] = {"week": ci(act_w), "ros": ci(act_r), "total": ci(act_w + act_r),
                                 "adds": float(act_a.mean()), "per_add": per_add(act_w + act_r, act_a)}
    for name in policies:
        w = np.array([t.policy_fp[name] for t in tws]) - hold
        r = np.array([t.policy_ros[name] for t in tws])
        a = np.array([t.policy_adds[name] for t in tws])
        out["policies"][name] = {"week": ci(w), "ros": ci(r), "total": ci(w + r), "adds": float(a.mean()),
                                 "per_add": per_add(w + r, a), "vs_actual": ci((w + r) - (act_w + act_r)),
                                 "vs_actual_week": ci(w - act_w)}
    if base in policies:
        bw = np.array([t.policy_fp[base] for t in tws]) + np.array([t.policy_ros[base] for t in tws])
        for name in policies:
            tot = np.array([t.policy_fp[name] for t in tws]) + np.array([t.policy_ros[name] for t in tws])
            out["policies"][name]["vs_base"] = {"base": base, "total": ci(tot - bw)}
    out["base"] = base
    return out


def ensure_schema(con) -> None:
    con.executescript(SCHEMA)


def save(con, tws, m: dict, policies: list[MovePolicy], label: str, part: str, season: int, weeks: list[str],
         teams: str, now: datetime, note: str = "") -> None:
    ensure_schema(con)
    shared = {k: v for k, v in m.items() if k != "policies"}
    for name, res in m.get("policies", {}).items():
        pol = next((p for p in policies if p.name == name), None)
        con.execute("INSERT INTO move_replays(at, label, policy, params, part, season, weeks, teams, n_team_weeks,"
                    " metrics, note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (store.iso(now), label, name, json.dumps(pol.params() if pol else {}, sort_keys=True), part,
                     season, json.dumps(weeks), teams, m.get("n_team_weeks", 0), json.dumps({**shared, **res}), note))
    con.commit()


__all__ = ["MovePolicy", "POLICIES", "TeamWeek", "replay", "metrics", "save", "standings_points", "ROS_WEIGHTS"]
