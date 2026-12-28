"""Walk-forward backtest harness: every game predicted from data known before it, scored on held-out weeks.

How a run works (`run()`):
- Folds are matchup weeks (Monday to Sunday). Rolling origin: before week k, `model.fit(view, train)` sees only the
  days before week k (and the outcomes of earlier weeks); then every game of week k is predicted.
- Two horizons, each with its own cut-off (both follow core.timing.decision_window: a day's stats count once the
  day is over):
    next_day: a game on day D is predicted from days up to D-1 (the daily lineup / add decision);
    week:     every game of week k is predicted from days before its Monday (the weekly add/drop and ranking call).
- Outcomes are conditional on playing (the game happened and he logged minutes): P(plays) is scored separately
  once the recorder has enough tagged weeks.
- Parts: `validation` = weeks of the evaluated seasons before the holdout; `holdout` = the last HOLDOUT_WEEKS
  complete weeks of the current season, opened at most once per phase (store meta `holdout:<phase>`).

Metrics (`metrics()`), each with a 90% bootstrap interval (players resampled; ranking: weeks resampled), and every
model's difference from the baseline on the same draws:
  per-game MAE, bias (actual - predicted, FP/game), weekly-total error (% of actual, player-weeks with 2+ games),
  ranking accuracy (same-week player pairs ordered right by weekly total; all players and the relevant pool),
  80% range coverage, and bias / MAE per subgroup (return from absence, teammate out, traded, rookie, starter,
  bench). Results are stored in the `backtests` table for the scoreboard (engine/scoreboard.py).
"""
import json
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime
from statistics import fmean

import numpy as np

from engine import store
from engine.history import Actual, History, Target, View, day_before, week_of

HORIZONS = ("next_day", "week")
HOLDOUT_WEEKS = 2
# Weeks (Mondays) kept shut for the next holdout: in no validation split, and no holdout opens until all are final.
# While none of them is over, the holdout is the last HOLDOUT_WEEKS complete weeks. Clear it once they are opened.
RESERVED_WEEKS = ("2026-12-28", "2027-01-04")
MIN_PRIOR = 5                 # a game is scored once the player has this many played games this season before it
POOL_SIZE = 200               # "relevant pool" for ranking: top players by season FP/G known at the week's start
RANGE = (0.10, 0.90)          # the range models report: an 80% interval
TEAMMATE_STAR_FPG = 30.0      # "teammate out" subgroup: a teammate averaging this much sat
RETURN_MISSED, RETURN_GAMES = 3, 3
TRADED_GAMES = 10
BOOT = 400
SUBGROUPS = ("all", "return", "teammate_out", "traded", "rookie", "starter", "bench")

BACKTEST_SCHEMA = """
CREATE TABLE IF NOT EXISTS backtests (
    bt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT, label TEXT, model TEXT, params TEXT, part TEXT, horizon TEXT, seasons TEXT, weeks TEXT,
    baseline TEXT, n_games INTEGER, metrics TEXT, note TEXT
);
"""


@dataclass(frozen=True, slots=True)
class Pred:
    fp: float
    minutes: float | None = None
    lo: float | None = None
    hi: float | None = None


class Model:
    """Subclass and set `name`; override predict (and fit, for models with learned sizes)."""
    name = "model"

    def __init__(self, **params):
        self.params = params

    def fit(self, view: View, train: list[tuple[Target, Actual]]) -> None:
        pass

    def predict(self, view: View, t: Target) -> Pred | None:
        raise NotImplementedError


def _quantiles(xs: list[float]) -> tuple[float | None, float | None]:
    if len(xs) < 5:
        return None, None
    q = np.quantile(np.asarray(xs), RANGE)
    return float(q[0]), float(q[1])


class SeasonAverage(Model):
    """Baseline: FP per game played this season so far; range = his own 10th-90th percentile games."""
    name = "season_avg"

    def predict(self, view, t):
        gs = view.games(t.player_id, t.season)
        if not gs:
            return None
        fps = [g.fp for g in gs]
        lo, hi = _quantiles(fps)
        return Pred(fmean(fps), fmean(g.minutes for g in gs), lo, hi)


class RecentAverage(Model):
    """FP per game over the last n games played this season."""
    name = "recent_avg"

    def __init__(self, n: int = 10):
        super().__init__(n=n)

    def predict(self, view, t):
        gs = view.games(t.player_id, t.season)[-self.params["n"]:]
        if not gs:
            return None
        fps = [g.fp for g in gs]
        lo, hi = _quantiles(fps)
        return Pred(fmean(fps), fmean(g.minutes for g in gs), lo, hi)


# ---------------- the run ----------------

@dataclass
class Row:
    t: Target
    a: Actual
    tags: frozenset
    prior_fpg: float           # season FP/G known at the cut-off (pool ranking)
    preds: dict = field(default_factory=dict)   # model name -> Pred


@dataclass
class Run:
    horizon: str
    part: str
    seasons: tuple[int, ...]
    weeks: list[tuple[int, str]]
    rows: list[Row]
    models: list[str]
    params: dict


def complete_weeks(hist: History, season: int) -> list[str]:
    """Matchup weeks of `season` whose Sunday is final (every team game of the week is final)."""
    by_week: dict[str, list[bool]] = defaultdict(list)
    for (s, _), sched in hist.team_sched.items():
        if s == season:
            for tg in sched:
                by_week[week_of(tg.date)].append(tg.final)
    return sorted(w for w, fin in by_week.items() if all(fin))


def stale_weeks(hist: History, season: int, today: str) -> list[str]:
    """Weeks already over by the calendar whose games are not all final in the store (a missed post-final snapshot).
    While there are any, "the last 2 complete weeks" are not the newest two: don't open a holdout. Once the first of
    RESERVED_WEEKS is over, the ones still being played count too: they open together."""
    done, this_week = set(complete_weeks(hist, season)), week_of(today)
    weeks = {week_of(tg.date) for (s, _), sched in hist.team_sched.items() if s == season for tg in sched}
    kept = weeks & set(RESERVED_WEEKS)
    return sorted(({w for w in weeks if w < this_week} | (kept if min(kept, default=this_week) < this_week else set()))
                  - done)


def split_weeks(hist: History, current: int, seasons: tuple[int, ...]) -> dict[str, list[tuple[int, str]]]:
    """validation: every complete week of `seasons` except the current season's last HOLDOUT_WEEKS; holdout: those.
    With RESERVED_WEEKS of the current season over, they are the holdout, and validation ends before them."""
    cur = complete_weeks(hist, current)
    kept = [w for w in cur if w in RESERVED_WEEKS]
    hold = [(current, w) for w in kept or cur[-HOLDOUT_WEEKS:]]
    val = []
    for s in seasons:
        ws = complete_weeks(hist, s)
        val += [(s, w) for w in ws if (s, w) not in hold and not (kept and s == current and w > kept[0])]
    return {"validation": sorted(val), "holdout": hold}


def cutoff(t: Target, horizon: str) -> str:
    """The last day whose stats a prediction may use."""
    return day_before(t.date) if horizon == "next_day" else day_before(t.week)


def known_at_cutoff(view: View, t: Target) -> Target:
    """Week horizon: of the teammates who sat the target game, keep only those who also sat the team's last game
    before the cut-off (an absence already running on Monday); a mid-week injury isn't known yet. Pre-lock tags are
    known for Monday's games only."""
    past = view.team_games(t.season, t.team)
    if not past:
        return replace(t, team_out=(), team_out_source="ongoing_at_cutoff", status=None)
    played = {g.player_id for g in view.game_players(past[-1].game_id) if g.team == t.team and g.played}
    still = tuple(q for q in t.team_out if q not in played)
    status = t.status if t.date == t.week else None      # Monday's tag is read before Monday's first tip
    return replace(t, team_out=still, team_out_source="ongoing_at_cutoff", status=status)


def tags_for(view: View, t: Target) -> frozenset:
    """Subgroups known before tip-off."""
    tags = {"all"}
    season_games = view.games(t.player_id, t.season, played_only=False)
    played = [g for g in season_games if g.played]
    last5 = played[-5:]
    starts = [g.started for g in last5 if g.started is not None]
    if starts:
        tags.add("starter" if sum(starts) * 2 >= len(starts) else "bench")
    if not any(view.games(t.player_id, s) for s in range(t.season - 3, t.season)):
        tags.add("rookie")
    if any(g.team != t.team for g in played) and sum(g.team == t.team for g in played) < TRADED_GAMES:
        tags.add("traded")
    # Return: the first RETURN_GAMES games back after missing RETURN_MISSED+ straight team games.
    sched = [tg.game_id for tg in view.team_games(t.season, t.team)]
    mine = {g.game_id for g in played if g.team == t.team}
    if mine:
        idx = [i for i, gid in enumerate(sched) if gid in mine] + [len(sched)]
        for j in range(len(idx) - 1, 0, -1):
            if idx[j] - idx[j - 1] - 1 >= RETURN_MISSED:
                if len(idx) - j <= RETURN_GAMES:
                    tags.add("return")
                break
    for q in t.team_out:
        qg = view.games(q, t.season)
        if len(qg) >= MIN_PRIOR and fmean(g.fp for g in qg) >= TEAMMATE_STAR_FPG:
            tags.add("teammate_out")
            break
    return frozenset(tags)


def run(hist: History, models: list[Model], weeks: list[tuple[int, str]], horizon: str = "next_day",
        part: str = "validation", min_prior: int = MIN_PRIOR, log=None,
        warmup: list[tuple[int, str]] = ()) -> Run:
    """Walk forward over `weeks` (ascending): fit each model on what came before the week, then predict its games.
    `warmup` weeks (earlier ones) are walked the same way but not scored: models that learn from their own scored
    games (the projection's range) start a short run, such as the holdout, as they would live."""
    assert horizon in HORIZONS
    names = [m.name for m in models]
    assert len(set(names)) == len(names), "model names must be unique"
    want = set(weeks)
    walk = sorted(want | set(warmup))
    by_season = {s: hist.outcomes(s) for s in sorted({s for s, _ in walk})}
    rows: list[Row] = []
    views: dict[str, View] = {}

    def view(d: str) -> View:
        if d not in views:
            if len(views) > 64:
                views.clear()
            views[d] = hist.view(d)
        return views[d]

    for season, wk in walk:
        scored = (season, wk) in want
        fit_view = hist.view(day_before(wk))
        train = [(t, a) for t, a in by_season[season] if t.week < wk]
        for m in models:
            m.fit(fit_view, train)
        n0 = len(rows)
        for t, a in by_season[season]:
            if t.week != wk:
                continue
            v = view(cutoff(t, horizon))
            if horizon == "week":
                t = known_at_cutoff(v, t)
            prior = v.games(t.player_id, t.season)
            if len(prior) < min_prior:
                continue
            row = Row(t, a, tags_for(v, t), fmean(g.fp for g in prior))
            for m in models:
                p = m.predict(v, t)
                if p is not None:
                    row.preds[m.name] = p
            if scored and len(row.preds) == len(models):     # score only games every model predicted (paired)
                rows.append(row)
        if log and scored:
            log(f"  {hist.week_label(season, wk)}: {len(rows) - n0} games")
    return Run(horizon, part, tuple(sorted({s for s, _ in weeks})), sorted(weeks), rows, names,
               {m.name: m.params for m in models})


# ---------------- metrics ----------------

def _ratio_boot(num: np.ndarray, den: np.ndarray, draws: np.ndarray) -> tuple[float, float, float]:
    """num, den: per cluster (C,) or per model (M, C). draws: (B, C) resample counts. -> point, lo, hi."""
    point = num.sum(-1) / den.sum(-1)
    with np.errstate(invalid="ignore", divide="ignore"):     # a draw with no weight in a tiny subgroup
        boot = (draws @ num.T if num.ndim == 2 else draws @ num) / (draws @ den.T if den.ndim == 2 else draws @ den)
    lo, hi = np.nanquantile(boot, [0.05, 0.95], axis=0)
    return point, lo, hi


def _draws(n_clusters: int, seed: int, b: int = BOOT) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.multinomial(n_clusters, np.full(n_clusters, 1 / n_clusters), size=b).astype(float)


def _ci(point, lo, hi, i=None) -> dict:
    g = (lambda x: float(x)) if i is None else (lambda x: float(x[i]))
    return {"v": g(point), "lo": g(lo), "hi": g(hi)}


def metrics(r: Run, baseline: str | None = None, seed: int = 7) -> dict:
    """Every metric per model, with 90% bootstrap intervals, plus each model's difference from `baseline`."""
    names = r.models
    baseline = baseline or names[0]
    M = len(names)
    rows = r.rows
    if not rows:
        return {"n_games": 0, "models": {}}
    players = sorted({x.t.player_id for x in rows})
    pidx = {p: i for i, p in enumerate(players)}
    C = len(players)
    pred = np.array([[x.preds[n].fp for x in rows] for n in names])          # (M, N)
    act = np.array([x.a.fp for x in rows])
    cl = np.array([pidx[x.t.player_id] for x in rows])

    def per_cluster(vals: np.ndarray) -> np.ndarray:            # (M, N) or (N,) -> summed per player
        if vals.ndim == 1:
            return np.bincount(cl, vals, C)
        return np.stack([np.bincount(cl, v, C) for v in vals])

    draws = _draws(C, seed)
    ones = per_cluster(np.ones(len(rows)))
    err = act[None, :] - pred
    out: dict = {"n_games": len(rows), "n_players": C, "baseline": baseline, "models": {n: {} for n in names}}

    def add(metric: str, num: np.ndarray, den: np.ndarray, scale: float = 1.0):
        p, lo, hi = _ratio_boot(num, den, draws)
        bi = names.index(baseline)
        with np.errstate(invalid="ignore", divide="ignore"):
            boot = (draws @ num.T) / (draws @ den.T)
        diff = boot - boot[:, [bi]]
        for i, n in enumerate(names):
            out["models"][n][metric] = {k: v * scale for k, v in _ci(p, lo, hi, i).items()}
            dl, dh = np.nanquantile(diff[:, i], [0.05, 0.95])
            out["models"][n][metric]["diff"] = {"v": float(p[i] - p[bi]) * scale, "lo": float(dl) * scale,
                                                "hi": float(dh) * scale}

    den_m = np.repeat(ones[None, :], M, 0)
    add("mae", per_cluster(np.abs(err)), den_m)
    add("bias", per_cluster(err), den_m)
    add("rmse_sq", per_cluster(err ** 2), den_m)
    for n in names:
        m = out["models"][n]["rmse_sq"]
        out["models"][n]["rmse"] = {"v": m["v"] ** 0.5, "lo": m["lo"] ** 0.5, "hi": m["hi"] ** 0.5}
        del out["models"][n]["rmse_sq"]

    # Weekly totals per player-week (2+ games).
    pw: dict[tuple, list[int]] = defaultdict(list)
    for i, x in enumerate(rows):
        pw[(x.t.player_id, x.t.season, x.t.week)].append(i)
    keys = [k for k, ix in pw.items() if len(ix) >= 2]
    if keys:
        wp = np.array([[pred[m, pw[k]].sum() for k in keys] for m in range(M)])
        wa = np.array([act[pw[k]].sum() for k in keys])
        wcl = np.array([pidx[k[0]] for k in keys])
        num = np.stack([np.bincount(wcl, np.abs(wa - wp[m]), C) for m in range(M)])
        den = np.repeat(np.bincount(wcl, wa, C)[None, :], M, 0)
        add("weekly_err", num, den, 100.0)
        out["n_player_weeks"] = len(keys)
        out.update(_ranking(r, keys, wp, wa, names, baseline, seed))

    # Range coverage (models that report a range).
    has = [n for n in names if all(x.preds[n].lo is not None for x in rows)]
    for n in has:
        inside = np.array([x.preds[n].lo <= x.a.fp <= x.preds[n].hi for x in rows], float)
        p, lo, hi = _ratio_boot(per_cluster(inside), ones, draws)
        out["models"][n]["coverage80"] = {"v": float(p) * 100, "lo": float(lo) * 100, "hi": float(hi) * 100}
        width = np.array([x.preds[n].hi - x.preds[n].lo for x in rows])
        out["models"][n]["range_width"] = float(width.mean())

    # Subgroups: bias and MAE.
    out["subgroups"] = {}
    for sg in SUBGROUPS:
        mask = np.array([sg in x.tags for x in rows])
        if mask.sum() < 30:
            out["subgroups"][sg] = {"n": int(mask.sum())}
            continue
        e = err[:, mask]
        c = cl[mask]
        n_sub = {"n": int(mask.sum())}
        o1 = np.bincount(c, np.ones(mask.sum()), C)
        for i, n in enumerate(names):
            pb, lb, hb = _ratio_boot(np.bincount(c, e[i], C), o1, draws)
            pm, lm, hm = _ratio_boot(np.bincount(c, np.abs(e[i]), C), o1, draws)
            n_sub[n] = {"bias": {"v": float(pb), "lo": float(lb), "hi": float(hb)},
                        "mae": {"v": float(pm), "lo": float(lm), "hi": float(hm)}}
        out["subgroups"][sg] = n_sub

    # Per week (for the chart): MAE and bias per model.
    out["per_week"] = []
    wk: dict[tuple, list[int]] = defaultdict(list)
    for i, x in enumerate(rows):
        wk[(x.t.season, x.t.week)].append(i)
    for k in sorted(wk):
        ix = wk[k]
        out["per_week"].append({"season": k[0], "week": k[1], "n": len(ix),
                                **{n: {"mae": float(np.abs(err[m, ix]).mean()), "bias": float(err[m, ix].mean())}
                                   for m, n in enumerate(names)}})
    return out


def _ranking(r: Run, keys, wp, wa, names, baseline, seed) -> dict:
    """Share of same-week player pairs ordered the right way by projected weekly total (ties in actual skipped).
    'all': every player-week with 2+ games; 'pool': the POOL_SIZE best by season FP/G known at the cut-off."""
    prior = {}
    for x in r.rows:
        prior[(x.t.player_id, x.t.season, x.t.week)] = x.prior_fpg
    out = {}
    for scope in ("all", "pool"):
        by_week: dict[tuple, list[int]] = defaultdict(list)
        for j, k in enumerate(keys):
            by_week[(k[1], k[2])].append(j)
        conc, tot = [], []
        for wkey in sorted(by_week):
            ix = by_week[wkey]
            if scope == "pool":
                ix = sorted(ix, key=lambda j: -prior[keys[j]])[:POOL_SIZE]
            a = wa[ix]
            da = np.sign(a[:, None] - a[None, :])
            upper = np.triu(np.ones_like(da, bool), 1) & (da != 0)
            tot.append(upper.sum())
            conc.append([((np.sign(wp[m, ix][:, None] - wp[m, ix][None, :]) == da) & upper).sum()
                         for m in range(len(names))])
        conc_a = np.array(conc, float).T            # (M, W)
        tot_a = np.array(tot, float)
        draws = _draws(len(tot_a), seed + 1)
        bi = names.index(baseline)
        boot = (draws @ conc_a.T) / (draws @ tot_a)[:, None]
        res = {}
        for i, n in enumerate(names):
            v = conc_a[i].sum() / tot_a.sum()
            lo, hi = np.quantile(boot[:, i], [0.05, 0.95])
            d = boot[:, i] - boot[:, bi]
            dl, dh = np.quantile(d, [0.05, 0.95])
            res[n] = {"v": float(v) * 100, "lo": float(lo) * 100, "hi": float(hi) * 100,
                      "diff": {"v": float(v - conc_a[bi].sum() / tot_a.sum()) * 100, "lo": float(dl) * 100,
                               "hi": float(dh) * 100}}
        out[f"ranking_{scope}"] = res
    return {"ranking": out}


# ---------------- storage and the holdout lock ----------------

def ensure_schema(con) -> None:
    con.executescript(BACKTEST_SCHEMA)


def save(con, r: Run, m: dict, label: str, now: datetime, note: str = "") -> list[int]:
    ensure_schema(con)
    ids = []
    weeks = json.dumps([f"{s}:{w}" for s, w in r.weeks])
    for n in r.models:
        mm = dict(m["models"].get(n, {}))
        mm["subgroups"] = {k: {"n": v["n"], **({n: v[n]} if n in v else {})} for k, v in m.get("subgroups", {}).items()}
        mm["per_week"] = [{"season": w["season"], "week": w["week"], "n": w["n"], **w[n]} for w in m.get("per_week", [])]
        mm["ranking"] = {k: v[n] for k, v in m.get("ranking", {}).items()}
        mm["n_player_weeks"] = m.get("n_player_weeks")
        cur = con.execute(
            "INSERT INTO backtests(at, label, model, params, part, horizon, seasons, weeks, baseline, n_games, metrics,"
            " note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (store.iso(now), label, n, json.dumps(r.params.get(n, {}), sort_keys=True), r.part, r.horizon,
             json.dumps(list(r.seasons)), weeks, m.get("baseline"), m["n_games"], json.dumps(mm), note))
        ids.append(cur.lastrowid)
    con.commit()
    return ids


class HoldoutLocked(RuntimeError):
    pass


def open_holdout(con, phase: str, now: datetime, force: bool = False) -> None:
    """The holdout is touched once per phase. Records the opening; refuses a second one unless forced."""
    key = f"holdout:{phase}"
    used = store.get_meta(con, key)
    if used and not force:
        raise HoldoutLocked(f"The holdout was already opened for phase {phase} at {used}.")
    store.set_meta(con, key, store.iso(now))
    con.commit()


__all__ = ["Pred", "Model", "SeasonAverage", "RecentAverage", "run", "metrics", "split_weeks", "complete_weeks", "stale_weeks",
           "cutoff", "tags_for", "save", "open_holdout", "HoldoutLocked",
           "HORIZONS"]


# Models the CLI (scripts/backtest.py) can run, by name. Phase C adds the projection engine here.
MODELS = {"season_avg": SeasonAverage, "recent_avg": RecentAverage}

from engine.projection import REGISTRY as _REGISTRY  # noqa: E402  (the projection engine's models)

MODELS.update(_REGISTRY)


def _minutes_model() -> Model:
    from engine.minutes import MinutesProjection      # it imports this module
    return MinutesProjection()


MODELS["engine_min"] = _minutes_model
