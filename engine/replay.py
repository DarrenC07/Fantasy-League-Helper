"""Lineup replay: every past fantasy day re-decided by the engine, scored on what actually happened.

For each team-day of the season (fantasy_lineups: every team's roster and slots per scoring period), the engine
builds its lineup from what was known before that day's first tip (stats through the day before; injury tags
where the recorder has them, otherwise the absence-streak P(plays)), and the result is compared with:
- the manager's actual lineup (slots as ESPN locked them; a manager could still react to news up to each tip,
  the engine decides before the first one), and
- the hindsight best (the best legal lineup with the actual box scores).
Measures, per policy: FP per team-day vs the actual lineup and vs hindsight (90% bootstrap intervals, team-weeks
resampled), share of the hindsight gap closed, and "start the right player" %: on contested days (more players
with a game than starting slots), the share of the hindsight-best starters the lineup also started.

News policies (engine/news_tags: the injury tag as the headlines had it at that moment, back to opening night):
`engine_news` decides once, NEWS_LEAD before the day's first tip; `engine_news_recheck` decides again NEWS_LEAD before
every later tip, with the players whose games have begun locked in place, as the live re-checks do. `engine_official` and
`engine_official_recheck` read the NBA's official injury report as well (engine/injuries).

Policies share a projection model (and its walk-forward fits); they differ in P(plays) use and the floor weight.
Projection models are fitted week by week on outcomes before the week, as in the backtest (engine/backtest.py).
"""
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import numpy as np
from espn_api.basketball.constant import POSITION_MAP

from engine import store
from engine.availability import StreakTable, recently_tagged
from engine.backtest import MODELS, _draws
from engine.history import History, day_before
from engine.lineup import Cand, Lineup, cands_from, day_outlook, optimize
from engine.injuries import InjuryTags
from engine.news_tags import NewsTags

IR_SLOT, BENCH_SLOT = "IR", "BE"
BOOT_SEED = 11
NEWS_LEAD = timedelta(minutes=45)      # decide this long before a tip: the live re-checks' lead (core/run_schedule)

REPLAY_SCHEMA = """
CREATE TABLE IF NOT EXISTS lineup_replays (
    rp_id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT, label TEXT, policy TEXT, params TEXT, part TEXT, season INTEGER, weeks TEXT, teams TEXT,
    n_team_days INTEGER, metrics TEXT, note TEXT
);
"""


@dataclass(frozen=True)
class Policy:
    name: str
    model: str = "engine"          # engine/backtest.MODELS name
    p_source: str = "model"        # "model": P(plays) from engine/availability; "none": P = 1 for everyone with a
    #                                game; "oracle": P = 1 if he played, else 0 (a DIAGNOSTIC that sees the outcome:
    #                                what perfect availability news would be worth; never a decision policy)
    floor_w: float = 0.0
    news: bool = False             # read the news tags published by NEWS_LEAD before the day's first tip
    recheck: bool = False          # with news: decide again NEWS_LEAD before every later tip
    official: bool = False         # with news: read the NBA's official injury report too (engine/injuries)

    def params(self) -> dict:
        out = {"model": self.model, "p_source": self.p_source, "floor_w": self.floor_w}
        return {**out, "news": True, "recheck": self.recheck, **({"official": True} if self.official else {})} \
            if self.news else out


POLICIES = {
    "engine": Policy("engine"),
    "engine_floor": Policy("engine_floor", floor_w=0.1),
    "engine_no_p": Policy("engine_no_p", p_source="none"),
    "season_avg": Policy("season_avg", model="season_avg"),
    "oracle_p": Policy("oracle_p", p_source="oracle"),
    "engine_news": Policy("engine_news", floor_w=0.1, news=True),
    "engine_min_news": Policy("engine_min_news", model="engine_min", floor_w=0.1, news=True),
    "engine_news_recheck": Policy("engine_news_recheck", floor_w=0.1, news=True, recheck=True),
    "engine_official": Policy("engine_official", floor_w=0.1, news=True, official=True),
    "engine_official_recheck": Policy("engine_official_recheck", floor_w=0.1, news=True, recheck=True, official=True),
}


@dataclass
class TeamDay:
    season: int
    period: int
    day: str
    week: str
    team_id: int
    n_with_game: int
    n_slots: int
    actual_fp: float
    recorded_fp: float | None             # ESPN's team points for the day (team_period_points), a cross-check
    best_fp: float
    best_set: frozenset
    actual_set: frozenset
    policy_fp: dict = field(default_factory=dict)        # policy -> FP its lineup scored
    policy_set: dict = field(default_factory=dict)       # policy -> frozenset of starters

    @property
    def contested(self) -> bool:
        return self.n_with_game > self.n_slots


def starter_slots(con) -> tuple[str, ...]:
    """The league's starting slots: as last read from ESPN (meta league_scoring), else as the recorded lineups use
    them (the most players any team-day put in each starting slot)."""
    saved = store.load_slots(con)
    if saved:
        return tuple(saved)
    out = []
    for sid, n in con.execute(
            "SELECT slot_id, MAX(c) FROM (SELECT season, period, team_id, slot_id, COUNT(*) c FROM fantasy_lineups "
            "GROUP BY 1, 2, 3, 4) GROUP BY slot_id ORDER BY slot_id"):
        name = POSITION_MAP.get(sid, str(sid))
        if name not in (IR_SLOT, BENCH_SLOT, "", "Rookie"):
            out += [name] * n
    return tuple(out)


def _eligible(con, slots) -> dict[int, frozenset]:
    starting = set(slots)
    out = {}
    for pid, raw in con.execute("SELECT player_id, eligible_slots FROM players"):
        ids = json.loads(raw) if raw else []
        out[pid] = frozenset(POSITION_MAP.get(i, str(i)) for i in ids) & starting
    return out


def _team_on_or_after(hist: History, player_id: int, season: int, day: str) -> int | None:
    """His NBA team on `day` as the roster showed it (live, ESPN's roster gives it): the team of his first box-score
    row on or after `day`. Roster membership is public before tip-off; whether he played is not used."""
    for g in hist.by_player.get(player_id, ()):
        if g.season == season and g.date >= day:
            return g.team
    return None


def _period_days(con, season: int) -> dict[int, str]:
    return {p: d for p, d in con.execute("SELECT period, date FROM periods WHERE season = ?", (season,))}


def replay(con, hist: History, season: int, weeks: list[str], policies: list[Policy], teams: list[int] | None = None,
           table: StreakTable | None = None, log=None) -> list[TeamDay]:
    """Replay every team-day of `weeks` (Mondays, ascending) of `season`, for `teams` (default: all)."""
    slots = starter_slots(con)
    starting = set(slots)
    elig = _eligible(con, slots)
    days = _period_days(con, season)
    table = table or StreakTable.fit(hist, tuple(s for s in hist.seasons if s < season))
    models = {name: MODELS[name]() for name in sorted({p.model for p in policies})}
    rosters: dict[tuple[int, int], list[tuple[int, str]]] = {}
    for period, team, pid, sid in con.execute(
            "SELECT period, team_id, player_id, slot_id FROM fantasy_lineups WHERE season = ?", (season,)):
        rosters.setdefault((period, team), []).append((pid, POSITION_MAP.get(sid, str(sid))))
    recorded = {(p, t): pts for p, t, pts in con.execute(
        "SELECT period, team_id, points FROM team_period_points WHERE season = ?", (season,))}
    all_teams = sorted({t for _, t in rosters})
    teams = teams or all_teams
    news_tags = {o: (InjuryTags if o else NewsTags).load(con) for o in {p.official for p in policies if p.news}}
    outcomes = hist.outcomes(season)
    actual_fp: dict[tuple[int, str], float] = {}
    played: set[tuple[int, str]] = set()
    for g in (g for gs in hist.by_player.values() for g in gs if g.season == season and g.played):
        actual_fp[(g.player_id, g.date)] = actual_fp.get((g.player_id, g.date), 0.0) + g.fp
        played.add((g.player_id, g.date))
    out: list[TeamDay] = []
    for wk in sorted(set(weeks)):
        fit_view = hist.view(day_before(wk))
        train = [(t, a) for t, a in outcomes if t.week < wk]
        for m in models.values():
            m.fit(fit_view, train)
        n0 = len(out)
        for i in range(7):
            day = (date.fromisoformat(wk) + timedelta(days=i)).isoformat()
            period = next((p for p, d in days.items() if d == day), None)
            if period is None or not any((period, t) in rosters for t in teams):
                continue
            view = hist.view(day_before(day))
            tags = hist.status.get((season, period), {})
            cleared = recently_tagged(hist, season, period)
            for team in teams:
                roster = [(pid, s) for pid, s in rosters.get((period, team), []) if s != IR_SLOT]
                if not roster:
                    continue
                pids = [pid for pid, _ in roster]
                teams_now = {p: t for p in pids if (t := _team_on_or_after(hist, p, season, day))}

                def outlooks(name, news=None):
                    return day_outlook(hist, view, models[name], table, pids, season, day, period,
                                       {p: tags[p] for p in pids if p in tags}, teams=teams_now, cleared=cleared,
                                       news=news)

                looks = {name: outlooks(name) for name in models}
                act = {pid: actual_fp.get((pid, day), 0.0) for pid in pids}
                any_look = next(iter(looks.values()))
                with_game = [pid for pid in pids if any_look[pid].game is not None]
                hind = optimize([Cand(pid, str(pid), elig.get(pid, frozenset()), act[pid], 0.0, "BE", False,
                                      pid in with_game) for pid in pids], slots)
                actual_set = frozenset(pid for pid, s in roster if s in starting)
                td = TeamDay(season, period, day, wk, team, len(with_game), len(slots),
                             sum(act[p] for p in actual_set), recorded.get((period, team)),
                             sum(act[p] for p in hind.starters), frozenset(p for p in hind.starters if act[p] > 0),
                             actual_set)
                for pol in policies:
                    if pol.news:
                        lu = _with_news(pol, any_look, elig, slots,
                                        lambda at, m=pol.model, src=news_tags[pol.official]:
                                        outlooks(m, src.tonight(day, at)))
                        td.policy_fp[pol.name] = sum(act[p] for p in lu.starters)
                        td.policy_set[pol.name] = frozenset(lu.starters)
                        continue
                    look = looks[pol.model]
                    cands = cands_from(look, elig)
                    if pol.p_source != "model":
                        def p_of(pid):
                            return 1.0 if pol.p_source == "none" else float(act[pid] > 0 or (pid, day) in played)
                        cands = [Cand(c.player_id, c.name, c.eligible, p_of(c.player_id) * look[c.player_id].fp,
                                      p_of(c.player_id) * (look[c.player_id].floor or 0.0), c.current_slot, False,
                                      c.has_game) for c in cands]
                    lu = optimize(cands, slots, pol.floor_w)
                    td.policy_fp[pol.name] = sum(act[p] for p in lu.starters)
                    td.policy_set[pol.name] = frozenset(lu.starters)
                out.append(td)
        if log:
            log(f"  week {wk}: {len(out) - n0} team-days")
    return out


def _with_news(pol: Policy, look: dict, elig: dict, slots, outlooks_at) -> Lineup:
    """The lineup set NEWS_LEAD before the day's first tip and, with `recheck`, set again NEWS_LEAD before each later
    tip: a player whose game has begun by then keeps the place he has. `outlooks_at(when)` = outlooks on that news."""
    tip = {pid: datetime.fromisoformat(o.game.tip) for pid, o in look.items() if o.game is not None}
    lu = Lineup()
    for first in sorted(set(tip.values()))[:None if pol.recheck else 1]:
        at = first - NEWS_LEAD
        lu = optimize(cands_from(outlooks_at(at), elig, current=lu.starters,
                                 locked={pid for pid, t in tip.items() if t <= at}), slots, pol.floor_w)
    return lu


# ---------------- metrics ----------------

def metrics(days: list[TeamDay], policies: list[str], base: str | None = None, seed: int = BOOT_SEED) -> dict:
    """Per policy (and the manager's 'actual'): FP per team-day, diff vs actual and vs hindsight with 90% intervals
    (team-weeks resampled), gap closed, start-the-right-player % on contested days; with `base`, every policy's
    paired difference from that policy on the same draws (FP per team-day and right %)."""
    if not days:
        return {"n_team_days": 0}
    keys = sorted({(d.team_id, d.week) for d in days})
    kidx = {k: i for i, k in enumerate(keys)}
    cl = np.array([kidx[(d.team_id, d.week)] for d in days])
    C = len(keys)
    draws = _draws(C, seed)

    def per_cluster(vals: np.ndarray) -> np.ndarray:
        return np.bincount(cl, weights=vals, minlength=C)

    act = np.array([d.actual_fp for d in days])
    best = np.array([d.best_fp for d in days])
    cont = np.array([d.contested for d in days], dtype=float)
    out: dict = {"n_team_days": len(days), "n_contested": int(cont.sum()), "n_clusters": C,
                 "actual_fp": float(act.mean()), "best_fp": float(best.mean()),
                 "recorded_match": float(np.mean([abs(d.actual_fp - d.recorded_fp) < 0.01 for d in days
                                                  if d.recorded_fp is not None]) * 100)
                 if any(d.recorded_fp is not None for d in days) else None,
                 "policies": {}}

    def ratio(num, den):
        a, b = per_cluster(num), per_cluster(den)
        point = a.sum() / b.sum() if b.sum() else float("nan")
        with np.errstate(invalid="ignore", divide="ignore"):
            boot = (draws @ a) / (draws @ b)
        lo, hi = np.nanquantile(boot, [0.05, 0.95])
        return {"v": float(point), "lo": float(lo), "hi": float(hi)}

    def right(sets_fn):
        num = np.array([len(sets_fn(d) & d.best_set) if d.contested else 0 for d in days], dtype=float)
        den = np.array([len(d.best_set) if d.contested else 0 for d in days], dtype=float)
        r = ratio(num, den)
        return {k: v * 100 for k, v in r.items()}

    gap = best - act
    for name in ["actual"] + policies:
        fp = act if name == "actual" else np.array([d.policy_fp[name] for d in days])
        sets = (lambda d: d.actual_set) if name == "actual" else (lambda d, n=name: d.policy_set[n])
        res = {"fp": ratio(fp, np.ones(len(days))), "vs_best": ratio(fp - best, np.ones(len(days))),
               "right_pct": right(sets)}
        if name != "actual":
            res["vs_actual"] = ratio(fp - act, np.ones(len(days)))
            g = ratio(fp - act, gap)
            res["gap_closed"] = {k: v * 100 for k, v in g.items()}
            res["wins"] = int(np.sum(fp > act + 1e-9))
            res["losses"] = int(np.sum(fp < act - 1e-9))
        out["policies"][name] = res
    if base in policies:
        bfp = np.array([d.policy_fp[base] for d in days])
        cnum = lambda n: np.array([len(d.policy_set[n] & d.best_set) if d.contested else 0 for d in days], float)
        den = np.array([len(d.best_set) if d.contested else 0 for d in days], dtype=float)
        for name in policies:
            fp = np.array([d.policy_fp[name] for d in days])
            r = ratio(cnum(name) - cnum(base), den)
            out["policies"][name]["vs_base"] = {"base": base, "fp": ratio(fp - bfp, np.ones(len(days))),
                                                "right_pct": {k: v * 100 for k, v in r.items()}}
    out["base"] = base
    weeks = sorted({d.week for d in days})
    out["per_week"] = []
    for w in weeks:
        sel = [d for d in days if d.week == w]
        row = {"week": w, "n": len(sel), "actual": float(np.mean([d.actual_fp for d in sel])),
               "best": float(np.mean([d.best_fp for d in sel]))}
        for name in policies:
            row[name] = float(np.mean([d.policy_fp[name] for d in sel]))
        out["per_week"].append(row)
    return out


def ensure_schema(con) -> None:
    con.executescript(REPLAY_SCHEMA)


def save(con, days: list[TeamDay], m: dict, policies: list[Policy], label: str, part: str, season: int,
         weeks: list[str], teams: str, now: datetime, note: str = "") -> list[int]:
    """One row per policy (plus 'actual'); metrics JSON carries the shared numbers too."""
    ensure_schema(con)
    shared = {k: v for k, v in m.items() if k != "policies"}
    ids = []
    for name, res in m.get("policies", {}).items():
        pol = next((p for p in policies if p.name == name), None)
        cur = con.execute(
            "INSERT INTO lineup_replays(at, label, policy, params, part, season, weeks, teams, n_team_days, metrics,"
            " note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (store.iso(now), label, name, json.dumps(pol.params() if pol else {}, sort_keys=True), part, season,
             json.dumps(weeks), teams, m["n_team_days"], json.dumps({**shared, **res}), note))
        ids.append(cur.lastrowid)
    con.commit()
    return ids
