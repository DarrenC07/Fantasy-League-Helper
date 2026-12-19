"""Per-game projection: the one outlook every decision reads (phase C of the engine rebuild).

For a player's game, given only what is known at the cut-off (a `View` and a `Target`), `Projection.predict` returns
the expected fantasy points IF HE PLAYS, the expected minutes, and an 80% range. P(plays) is a separate piece
(status priors until the recorder has enough tagged weeks).

The model kept by the accuracy loop (every factor beat noise in the walk-forward backtest; docs/DESIGN.md):
  FP = FP-per-minute x minutes x teammate-out x return ramp
- FP per minute: this season's rate, shrunk toward a prior worth `prior_min` minutes, blended with the last
  `rec_n` games' rate (`rec`). The prior is the player's own previous-season rate when he has one (skill travels
  with a player), mixed with the league rate in proportion to how many minutes back it (`ls_min` for full trust).
- Minutes: season average, last-10 average (`m10`) and last-`ms_n` average (`ms`): a minutes trend picks up role
  changes before the season average does.
- Teammate out: when a teammate averaging `tm_star`+ FP sits, the player's own split without him (measured vs
  games WITH him, so a long absence already in the season average isn't counted twice), shrunk toward
  +`tm_prior` with `tm_n0` games of weight, applied at `tm` strength. Strongest single bump.
- Return ramp: x`ret` for the first `ret_n` games back after missing `ret_missed`+ straight team games.
- Range: quantiles of the model's own past errors standardized by sqrt(prediction), learned walk-forward (only
  games already scored, via `fit`); before enough are scored, the player's own spread around the projection.
"""
from collections import deque
from dataclasses import dataclass
from statistics import fmean

import numpy as np

from engine.backtest import Model, Pred
from engine.history import Target, View

DEFAULTS = dict(
    prior_min=300.0, last_season=1.0, ls_min=500.0,
    rec=0.2, rec_n=5,
    m10=0.5, ms=0.2, ms_n=3,
    tm=0.5, tm_star=30.0, tm_prior=0.10, tm_n0=3.0, tm_clamp=(0.85, 1.5),
    ret=0.9, ret_n=3, ret_missed=3,
    range_mode="resid",     # "resid": learned from past errors; "own": the player's own spread
)
# The spike's middle ground, as ported first (the reference the loop started from).
MIDDLE = {**DEFAULTS, "prior_min": 150.0, "last_season": 0.0, "m10": 0.3, "ms": 0.0, "range_mode": "own"}
RESID_KEEP = 30000          # most recent errors kept for the range
RESID_MIN = 300             # fewer than this: the player's own spread
RANGE = (0.10, 0.90)


@dataclass(frozen=True, slots=True)
class Parts:
    """The pieces of a projection (reports show them; tests check them)."""
    fpm: float
    minutes: float
    tm_mult: float
    ret_mult: float
    fp: float


def _scale(pred: float) -> float:
    return max(pred, 4.0) ** 0.5


class Projection(Model):
    name = "engine"

    def __init__(self, name: str | None = None, **params):
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise TypeError(f"unknown projection parameter(s): {', '.join(sorted(unknown))}")
        super().__init__(**{**DEFAULTS, **params})
        if name:
            self.name = name
        self._pending: dict[tuple[int, int], float] = {}
        self._resid: deque = deque(maxlen=RESID_KEEP)
        self._q: tuple[float, float] | None = None

    # ---------------- the range, learned from its own scored games ----------------

    def fit(self, view, train):
        for t, a in train:
            pred = self._pending.pop((t.player_id, t.game_id), None)
            if pred is not None:
                self._resid.append((a.fp - pred) / _scale(pred))
        if len(self._resid) >= RESID_MIN:
            q = np.quantile(np.fromiter(self._resid, float), RANGE)
            self._q = (float(q[0]), float(q[1]))

    # ---------------- the projection ----------------

    def parts(self, view: View, t: Target) -> Parts | None:
        P = self.params
        gs = view.games(t.player_id, t.season)
        if not gs:
            return None
        lg = view.league_fpm(t.season) or view.league_fpm(t.season - 1) or 1.0
        prior = lg
        if P["last_season"]:
            prev = view.games(t.player_id, t.season - 1)
            pm = sum(g.minutes for g in prev)
            if pm > 0:
                w = P["last_season"] * min(1.0, pm / P["ls_min"])
                prior = w * sum(g.fp for g in prev) / pm + (1 - w) * lg
        fpm_s = (sum(g.fp for g in gs) + P["prior_min"] * prior) / (sum(g.minutes for g in gs) + P["prior_min"])
        rec = gs[-P["rec_n"]:]
        rm = sum(g.minutes for g in rec)
        fpm = (1 - P["rec"]) * fpm_s + P["rec"] * (sum(g.fp for g in rec) / rm if rm else fpm_s)
        minutes = ((1 - P["m10"] - P["ms"]) * fmean(g.minutes for g in gs)
                   + P["m10"] * fmean(g.minutes for g in gs[-10:])
                   + P["ms"] * fmean(g.minutes for g in gs[-P["ms_n"]:]))
        tm = 1 + P["tm"] * (self._teammate_mult(view, t, gs) - 1) if P["tm"] else 1.0
        ret = P["ret"] if P["ret"] != 1 and self._games_back(view, t, gs) else 1.0
        return Parts(fpm, minutes, tm, ret, fpm * minutes * tm * ret)

    def predict(self, view, t):
        pp = self.parts(view, t)
        if pp is None:
            return None
        fp = pp.fp
        self._pending[(t.player_id, t.game_id)] = fp
        if self.params["range_mode"] == "resid" and self._q:
            s = _scale(fp)
            return Pred(fp, pp.minutes, fp + self._q[0] * s, fp + self._q[1] * s)
        xs = [g.fp for g in view.games(t.player_id, t.season)]
        if len(xs) < 5:
            return Pred(fp, pp.minutes)
        q = np.quantile(np.asarray(xs) - fmean(xs) + fp, RANGE)
        return Pred(fp, pp.minutes, float(q[0]), float(q[1]))

    # ---------------- situational factors ----------------

    def _teammate_mult(self, view: View, t: Target, gs) -> float:
        """Strongest bump from a sitting teammate averaging tm_star+ FP, relative to the season average."""
        P = self.params
        if not t.team_out:
            return 1.0
        mine = [g for g in gs if g.team == t.team]
        base = fmean(g.fp for g in gs)
        if not mine or base <= 0:
            return 1.0
        best = 1.0
        for q in t.team_out:
            qg = [g for g in view.games(q, t.season) if g.team == t.team]
            if len(qg) < 5 or fmean(g.fp for g in qg) < P["tm_star"]:
                continue
            qids = {g.game_id for g in qg}
            withq = [g.fp for g in mine if g.game_id in qids]
            if not withq:
                continue
            without = [g.fp for g in mine if g.game_id not in qids and g.date > qg[0].date]
            bw = fmean(withq)
            own = fmean(without) / bw if without and bw > 0 else 1 + P["tm_prior"]
            n = len(without)
            m = (n * own + P["tm_n0"] * (1 + P["tm_prior"])) / (n + P["tm_n0"])
            m = min(P["tm_clamp"][1], max(P["tm_clamp"][0], m))
            best = max(best, bw * m / base)
        return best

    def _games_back(self, view: View, t: Target, gs) -> bool:
        """True when this is one of the first ret_n games back after missing ret_missed+ straight team games."""
        P = self.params
        sched = [tg.game_id for tg in view.team_games(t.season, t.team)]
        mine = {g.game_id for g in gs if g.team == t.team}
        idx = [i for i, gid in enumerate(sched) if gid in mine] + [len(sched)]
        for j in range(len(idx) - 1, 0, -1):
            if idx[j] - idx[j - 1] - 1 >= P["ret_missed"]:
                return len(idx) - j <= P["ret_n"]
        return False


# Models the backtest CLI can run (engine/backtest.MODELS): zero-argument factories.
REGISTRY = {
    "middle": lambda: Projection("middle", **MIDDLE),
    "engine": lambda: Projection("engine"),
}
