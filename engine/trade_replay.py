"""Trade replay: the trade engine's suggestions on past weeks, scored for BOTH teams on what actually happened.

Every Monday, for every team, the engine builds the market from what was known (stats through Sunday, that Monday's
rosters, free agents on no roster) and takes its best suggestions (engine/trades.suggest). Each is assumed accepted, and both rosters play the next WINDOW days (never past `limit_day`) with and without it, each day with the
hindsight-best lineup on the actual box scores. Forced cuts, open spots and the wire are handled as the suggestion
handled them. Measures: our realized gain, the other side's (a fair trade leaves it near zero or better), and how
much of the predicted gain came true.

Policies: "engine" (the live rule: must gain on projection AND actual form), "projection" and "averages" (one measure
only, for everything), "even" (a random fair trade they could take, no gain asked: what fairness alone gives).

Also here: the league's own trades judged on the rosters before them (`actual_trades`), and how well the season-long
per-game values trades rest on predict what players then scored (`value_check`).

Limits: nobody refuses a trade in a replay, windows of consecutive weeks overlap, and injury tags exist only from
Dec 18 2026.
"""
import json
import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import combinations

import numpy as np

from engine import store
from engine import trades as td
from engine.availability import StreakTable, recently_tagged
from engine.backtest import MODELS, _draws
from engine.history import History, day_before
from engine.move_replay import (TRADE_TYPES, Realized, _as_pool, _asset, _monday, _pool, _returns_by_period,
                                _with_slot)
from engine.moves import fill_board, game_dates
from engine.replay import _eligible, _period_days, _team_on_or_after, starter_slots

WINDOW = 28                 # days a suggested trade is followed
POLICIES = ("engine", "projection", "averages", "even")
BOOT_SEED = 17

SCHEMA = """
CREATE TABLE IF NOT EXISTS trade_replays (
    tr_id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT, label TEXT, policy TEXT, part TEXT, season INTEGER, weeks TEXT, n_team_weeks INTEGER, metrics TEXT, note TEXT
);
"""


@dataclass
class TradeWeek:
    """One suggestion for one team on one Monday (a team with none has one row: partner None, every number 0)."""
    season: int
    week: str
    team: int
    policy: str
    partner: int | None
    give: list[int]
    get: list[int]
    pred_me: float              # lineup FP over the window: predicted, then realized
    pred_them: float
    real_me: float
    real_them: float
    days: int
    index: float = 0.0          # acceptance index
    gain: float = 0.0           # predicted for the whole season


class Season:
    """What every replayed day reads from the store."""

    def __init__(self, con, hist: History, season: int, table: StreakTable | None = None, shape: dict | None = None,
                 model: str = "engine"):
        self.hist, self.season, self.shape = hist, season, shape or store.load_shape(con)
        self.slots = starter_slots(con)
        self.elig = _eligible(con, self.slots)
        self.names = dict(con.execute("SELECT player_id, name FROM players").fetchall())
        self.period_day = _period_days(con, season)
        self.day_period = {d: p for p, d in self.period_day.items()}
        self.final_day = self.period_day.get(self.shape.get("final_period"))
        self.table = table or StreakTable.fit(hist, tuple(s for s in hist.seasons if s < season))
        self.model, self.averages = MODELS[model](), MODELS["season_avg"]()
        self.returns = _returns_by_period(con, season)
        self.players = [pid for pid, gs in hist.by_player.items() if any(g.season == season for g in gs)]
        self.name_value = td.name_values(con, season)
        self.rosters: dict[int, dict[int, dict[int, str]]] = {}
        from espn_api.basketball.constant import POSITION_MAP
        for period, team, pid, sid in con.execute(
                "SELECT period, team_id, player_id, slot_id FROM fantasy_lineups WHERE season = ?", (season,)):
            self.rosters.setdefault(period, {}).setdefault(team, {})[pid] = POSITION_MAP.get(sid, str(sid))
        self.trades = con.execute(
            f"SELECT topic_id, at, player_id, from_id, to_id FROM transactions WHERE season = ? AND type_id IN "
            f"({','.join('?' * len(TRADE_TYPES))}) ORDER BY at", (season, *TRADE_TYPES)).fetchall()
        self.real = Realized(hist, season, self.elig, self.slots)

    def market(self, day: str, roster_period: int | None = None) -> td.Market:
        """Every roster of `roster_period` (default: the day's own) and the free agents on `day`, from stats through the
        day before."""
        period = self.day_period[day]
        rosters = self.rosters[roster_period or period]
        view = self.hist.view(day_before(day))
        on_roster = {p for r in rosters.values() for p in r}
        tags = self.hist.status.get((self.season, period), {})
        rets, ofs = self.returns.get(period, ({}, set()))
        pool_ids = _pool(view, self.season, self.players, on_roster)
        make = lambda p: _asset(p, self.names, self.elig, view, self.season, tags, rets, ofs, day)     # noqa: E731
        teams = {t: [_with_slot(make(p), s) for p, s in r.items()] for t, r in rosters.items()}
        rostered = [a for r in teams.values() for a in r]
        pool = [_as_pool(make(p), False, day) for p in pool_ids]
        monday = _monday(day)
        days = [d for d in ((date.fromisoformat(monday) + timedelta(days=i)).isoformat() for i in range(7))
                if d >= day and d in self.day_period]
        now_on = {a.player_id: tm for a in rostered + pool
                  if (tm := _team_on_or_after(self.hist, a.player_id, self.season, day))}
        cleared = recently_tagged(self.hist, self.season, period)
        board, form = (fill_board(self.hist, view, m, self.table, self.season, day, days, self.slots, rostered, pool,
                                  self.shape["active_cap"], self.shape["ir_slots"], tags, rets, now_on, day, cleared,
                                  {d: self.day_period[d] for d in days}, self.final_day)
                       for m in (self.model, self.averages))
        dates = game_dates(self.hist, view, self.season, day, days[-1], rostered + pool, now_on, self.final_day, day,
                           self.table)
        seen = {a.player_id: td.seen_value(a.fpg, a.gp, self.name_value.get(a.player_id)) for a in rostered + pool}
        return td.Market(board, form, teams, dates, seen)

    def window(self, day: str, limit_day: str | None) -> list[str]:
        out = [(date.fromisoformat(day) + timedelta(days=i)).isoformat() for i in range(WINDOW)]
        return [d for d in out if d in self.day_period and (limit_day is None or d <= limit_day)]


def _until(m: td.Market, end: str) -> td.Market:
    """The same market with games counted only through `end`: what the values predict for the window."""
    return td.Market(m.board, m.form, m.teams, {p: tuple(d for d in ds if d <= end) for p, ds in m.dates.items()}, m.seen)


def _fielded(m: td.Market, team: int, gives: list, gets: list) -> tuple[frozenset, frozenset]:
    """(players without the trade, with it), as the suggestion settled them."""
    gone = {a.player_id for a in gives}
    before = m.fielded(m.teams[team])[0]
    after = m.fielded([a for a in m.teams[team] if a.player_id not in gone] + gets,
                      frozenset(a.player_id for a in gets))[0]
    return before, after


def _random_even(m: td.Market, team: int, seed: str, n: int = 1) -> list[td.TradeEval]:
    """`n` random fair trades the other side could take, nothing asked of the gain."""
    rng = random.Random(seed)
    others = [t for t in m.teams if t != team]
    mine = [a for a in m.teams[team] if td.suggestable(m, a)]
    pool = [(t, g, x) for t in others for g, x in td.shapes(mine, [a for a in m.teams[t] if td.suggestable(m, a)])]
    rng.shuffle(pool)
    out: list[td.TradeEval] = []
    for t, give, get in pool:
        if td.even(m, give, get) and td.acceptance(m, t, get, give).label != "unlikely":
            ev = td.evaluate(m, team, t, [a.player_id for a in give], [a.player_id for a in get])
            if ev.fair:
                out.append(ev)
                if len(out) == n:
                    break
    return out


def replay_week(s: Season, wk: str, limit_day: str | None = None, policies=POLICIES, top: int = 1) -> list[TradeWeek]:
    """Every team's `top` suggestions of every policy on Monday `wk` (at most td.PER_TEAM per partner), each followed on
    its own for both sides."""
    days = s.window(wk, limit_day)
    if not days or s.day_period.get(wk) not in s.rosters:
        return []
    m = s.market(wk)
    markets = {"engine": m, "projection": td.Market(m.board, m.board, m.teams, m.dates, m.seen),
               "averages": td.Market(m.form, m.form, m.teams, m.dates, m.seen), "even": m}
    short = {n: _until(markets[n], days[-1]) for n in policies}
    out = []
    for team in sorted(m.teams):
        for name in policies:
            mk = markets[name]
            evs = _random_even(mk, team, f"{s.season}-{wk}-{team}", top) if name == "even" else \
                td.suggest(mk, team, limit=top)
            if not evs:
                out.append(TradeWeek(s.season, wk, team, name, None, [], [], 0.0, 0.0, 0.0, 0.0, len(days)))
            for ev in evs:
                pred, real = [], []
                for x in (ev.me, ev.them):
                    before, after = _fielded(mk, x.team, x.gives, x.gets)
                    lu = short[name].lineups
                    pred.append(sum(lu.totals(after)) - sum(lu.totals(before)))
                    real.append(s.real.span(days, after) - s.real.span(days, before))
                out.append(TradeWeek(s.season, wk, team, name, ev.them.team, [a.player_id for a in ev.me.gives],
                                     [a.player_id for a in ev.me.gets], pred[0], pred[1], real[0], real[1], len(days),
                                     ev.accept.index, ev.me.gain))
    return out


def replay(con, hist: History, season: int, weeks: list[str], limit_day: str | None = None,
           table: StreakTable | None = None, shape: dict | None = None, policies=POLICIES,
           top: int = 1) -> list[TradeWeek]:
    """`replay_week` over `weeks`. Nothing is learned from week to week, so weeks can also run in separate processes
    (scripts/trade_replay.py does)."""
    s = Season(con, hist, season, table, shape)
    return [r for wk in weeks for r in replay_week(s, wk, limit_day, policies, top)]


def metrics(rows: list[TradeWeek], base: str | None = None, seed: int = BOOT_SEED) -> dict:
    """Per policy, in FP per 7 days: realized gain per team-week (the average of its suggestions, 0 with none), and per
    suggested trade the realized gain on each side, the predicted one, the share of it that came true, and the realized
    imbalance (half the difference between the sides). 90% bootstrap over team-weeks: the suggestions of one team-week
    share players, so they count as one cluster."""
    keys = sorted({(r.week, r.team) for r in rows})
    draws = _draws(len(keys), seed)
    out: dict = {"n_team_weeks": len(keys), "policies": {}}
    rate = lambda r, k: getattr(r, k) * 7 / r.days      # noqa: E731
    by: dict = defaultdict(list)
    for r in rows:
        if r.partner is not None:
            by[(r.policy, r.week, r.team)].append(r)

    def ci(sums, counts) -> dict:
        """sum / count over team-weeks, resampled together."""
        sums, counts = np.asarray(sums, dtype=float), np.asarray(counts, dtype=float)
        if not counts.sum():
            return {"v": float("nan"), "lo": float("nan"), "hi": float("nan")}
        den = draws @ counts
        lo, hi = np.quantile((draws @ sums)[den > 0] / den[den > 0], [0.05, 0.95])
        return {"v": float(sums.sum() / counts.sum()), "lo": float(lo), "hi": float(hi)}

    ones, avg = np.ones(len(keys)), {}
    for n in dict.fromkeys(r.policy for r in rows):
        sel = [by[(n, *k)] for k in keys]
        cnt = [len(ts) for ts in sel]
        total = lambda f: [sum(f(r) for r in ts) for ts in sel]     # noqa: B023, E731
        me, them = total(lambda r: rate(r, "real_me")), total(lambda r: rate(r, "real_them"))
        pred_me, pred_them = sum(total(lambda r: rate(r, "pred_me"))), sum(total(lambda r: rate(r, "pred_them")))
        avg[n] = np.array([x / c if c else 0.0 for x, c in zip(me, cnt)])
        out["policies"][n] = {
            "n_trades": sum(cnt), "real_me": ci(avg[n], ones), "per_trade_me": ci(me, cnt), "per_trade_them": ci(them, cnt),
            "pred_me": pred_me / sum(cnt) if sum(cnt) else None, "pred_them": pred_them / sum(cnt) if sum(cnt) else None,
            "kept": sum(me) / pred_me if pred_me else None,
            "imbalance": ci([(x - y) / 2 for x, y in zip(me, them)], cnt)}
    for n, res in out["policies"].items():
        if base and base != n:
            res["vs_base"] = {"base": base, **ci(avg[n] - avg[base], ones)}
    return out


# ---------------- the league's own trades ----------------

def actual_trades(s: Season, before: str, limit_day: str) -> list[dict]:
    """Every two-sided trade processed before `before`, judged on the last rosters before it: the engine's VOR gap
    and verdict from side a's view, each side's acceptance index, and the FP per 7 days the players each side got then
    scored through `limit_day` (at most WINDOW days)."""
    deals: dict[str, list] = defaultdict(list)
    for topic, at, pid, frm, to in s.trades:
        deals[topic].append((at[:10], pid, frm, to))
    out = []
    for legs in deals.values():
        day, a = legs[0][0], legs[0][2]
        b = legs[0][3]
        give, get = [p for _, p, f, _ in legs if f == a], [p for _, p, f, _ in legs if f == b]
        if day >= before or not give or not get or day not in s.day_period:
            continue
        for period in (s.day_period[day], s.day_period.get(day_before(day))):       # the last rosters before it went through
            r = s.rosters.get(period, {})
            if set(give) <= set(r.get(a, ())) and set(get) <= set(r.get(b, ())):
                break
        else:
            continue
        m = s.market(day, period)
        ev = td.evaluate(m, a, b, give, get)
        days = s.window(day, limit_day)
        fp = lambda ids: sum(s.real.fp.get((p, d), 0.0) for p in ids for d in days) * 7 / len(days)    # noqa: E731
        out.append({"day": day, "a": a, "b": b, "give": give, "get": get, "gap": ev.me.vor_in - ev.me.vor_out,
                    "form_gap": ev.me.form_in - ev.me.form_out, "fair": ev.fair, "verdict": ev.verdict,
                    "gain": {a: ev.me.gain, b: ev.them.gain},
                    "index": {b: ev.accept.index, a: td.acceptance(m, a, ev.me.gives, ev.me.gets).index},
                    "got_fp7": {a: fp(get), b: fp(give)}, "days": len(days)})
    return out


# ---------------- do the season-long values hold? ----------------

def value_rows(s: Season, wk: str, limit_day: str | None = None) -> list[tuple]:
    """(player, week, team games, projected total, season-average total, actual total) for every player on the board."""
    days = s.window(wk, limit_day)
    if not days or s.day_period.get(wk) not in s.rosters:
        return []
    m, out = s.market(wk), []
    for a in m.board.roster + m.board.pool:
        later = sum(1 for d in m.dates[a.player_id] if d <= days[-1])
        n = later + sum(1 for d in m.board.days if d in days and m.board.outlooks[d][a.player_id].game is not None)
        if n:
            pred = [sum(b.outlooks[d][a.player_id].ev for d in b.days if d in days) + b.per_game[a.player_id] * later
                    for b in (m.board, m.form)]
            out.append((a.player_id, wk, n, *pred, sum(s.real.fp.get((a.player_id, d), 0.0) for d in days)))
    return out


def value_summary(rows: list[tuple]) -> dict:
    """The value a trade rests on (P(plays) x FP over every game, projection vs season average) against what each player
    scored over the window, missed games included: error per team game, and % of same-Monday player pairs ordered right
    by total. The difference has a 90% interval with players resampled."""
    if not rows:
        return {"n": 0}
    pairs = {"projection": [0, 0], "averages": [0, 0]}
    for wk in {r[1] for r in rows}:
        for x, y in combinations([r[3:] for r in rows if r[1] == wk], 2):
            if x[2] != y[2]:
                for i, k in enumerate(pairs):
                    pairs[k][0] += (x[i] - y[i]) * (x[2] - y[2]) > 0
                    pairs[k][1] += 1
    err = np.array([[abs(r[3] - r[5]) / r[2], abs(r[4] - r[5]) / r[2]] for r in rows])
    pids = sorted({r[0] for r in rows})
    ix = {p: i for i, p in enumerate(pids)}
    cl = np.array([ix[r[0]] for r in rows])
    diff = np.bincount(cl, weights=err[:, 0] - err[:, 1], minlength=len(pids))
    cnt = np.bincount(cl, minlength=len(pids)).astype(float)
    draws = _draws(len(pids), BOOT_SEED)
    lo, hi = np.quantile((draws @ diff) / (draws @ cnt), [0.05, 0.95])
    return {"n": len(rows), "mae": {"projection": float(err[:, 0].mean()), "averages": float(err[:, 1].mean())},
            "diff": {"v": float(diff.sum() / cnt.sum()), "lo": float(lo), "hi": float(hi)},
            "pairs": {k: 100 * a / b if b else float("nan") for k, (a, b) in pairs.items()}}


def value_check(con, hist: History, season: int, weeks: list[str], limit_day: str | None = None,
                table: StreakTable | None = None, shape: dict | None = None) -> dict:
    s = Season(con, hist, season, table, shape)
    return value_summary([r for wk in weeks for r in value_rows(s, wk, limit_day)])


def save(con, m: dict, label: str, part: str, season: int, weeks: list[str], now: datetime, note: str = "") -> None:
    con.executescript(SCHEMA)
    for name, res in m["policies"].items():
        con.execute("INSERT INTO trade_replays(at, label, policy, part, season, weeks, n_team_weeks, metrics, note) "
                    "VALUES(?,?,?,?,?,?,?,?,?)", (store.iso(now), label, name, part, season, json.dumps(weeks),
                                                  m["n_team_weeks"], json.dumps(res), note))
    con.commit()
