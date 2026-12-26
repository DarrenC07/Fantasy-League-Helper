"""Projection with a fitted minutes model: who is out tonight decides who plays (a challenger to engine/projection).

FP = the engine's FP per minute x expected minutes. The minutes are linear in what is known before tip-off, with
weights fitted on past seasons (`fit`; scripts/fit_minutes.py), never on the season being projected:
- his own minutes: season, last 10, last 3 and last game, share of his last 5 games started, team games missed;
- minutes set free tonight: the usual minutes (last 10 games) of every absent rotation player (ROTATION+ a game), and
  of those at his position or the next one, who free about twice as much for him;
- the same two over his team's last 3 games, with a negative weight: what an absence that is already running gave him
  is in his recent minutes, so only the change counts.
There are two sets of weights: `next_day` when tonight's whole list of absences is known (box score, news), `week` for
days ahead, when only the absences already running are and some more must be expected (Target.team_out_source).
This replaces the engine's star-teammate bump and return ramp: both work through minutes.

Tested on seasons it was not fitted on (next day, vs "engine"): 2026 MAE -0.12; Oct 20 - Dec 6 2026, with only the
absences known 45 minutes before tip, -0.094 [-0.137, -0.057]. The weights hardly move between seasons.
"""
from statistics import fmean

import numpy as np

from engine.availability import absence_streak
from engine.backtest import MIN_PRIOR, cutoff, known_at_cutoff
from engine.history import History, Target, View
from engine.projection import Parts, Projection

ROTATION = 15.0             # minutes a game that make a player's absence matter
MISSED_MAX = 10             # team games missed: capped
BOUNDS = (1.0, 44.0)
FEATURES = ("season", "last10", "last3", "last1", "started", "missed", "free", "free_near", "had", "had_near")
AHEAD = "ongoing_at_cutoff"
# Fitted on 2024-2026 (scripts/fit_minutes.py).
COEF = {"next_day": {"base": 1.546, "season": 0.212, "last10": 0.2597, "last3": 0.2894, "last1": 0.1224,
                     "started": 1.2477, "missed": -0.4261, "free": 0.0414, "free_near": 0.0418, "had": -0.0302,
                     "had_near": -0.0276},
        "week": {"base": 3.1729, "season": 0.2485, "last10": 0.2784, "last3": 0.2487, "last1": 0.0763,
                 "started": 1.1751, "missed": -0.2886, "free": 0.0266, "free_near": 0.028, "had": -0.0125,
                 "had_near": -0.0129}}


class MinutesProjection(Projection):
    name = "engine_min"

    def __init__(self, name: str | None = None, coef: dict[str, dict[str, float]] | None = None, **params):
        super().__init__(name, **params)
        self.coef = coef or COEF
        self._absent: dict[tuple[int, int, int], list[tuple[int, float]]] = {}

    def features(self, view: View, t: Target) -> list[float] | None:
        gs = view.games(t.player_id, t.season)
        if not gs:
            return None
        mins = [g.minutes for g in gs]
        last5 = gs[-5:]
        pos = view.position(t.player_id)

        def freed(absent: list[tuple[int, float]]) -> tuple[float, float]:
            others = [(q, m) for q, m in absent if q != t.player_id]
            return sum(m for _, m in others), sum(m for q, m in others if _near(pos, view.position(q)))

        free, free_near = freed(_rotation(view, t.season, t.team_out))
        mine = {g.game_id for g in gs[-3:]}
        recent = [freed(self._absent_from(view, t.season, t.team, tg))
                  for tg in view.team_games(t.season, t.team) if tg.game_id in mine]
        had, had_near = (fmean(x) for x in zip(*recent)) if recent else (0.0, 0.0)
        missed = min(MISSED_MAX, absence_streak(view, t.player_id, t.season, t.team)[0])
        return [fmean(mins), fmean(mins[-10:]), fmean(mins[-3:]), mins[-1], fmean(bool(g.started) for g in last5),
                missed, free, free_near, had, had_near]

    def parts(self, view: View, t: Target) -> Parts | None:
        base = super().parts(view, t)
        if base is None:
            return None
        x = self.features(view, t)
        w = self.coef["week" if t.team_out_source == AHEAD else "next_day"]
        m = w["base"] + sum(w[f] * v for f, v in zip(FEATURES, x))
        m = min(BOUNDS[1], max(BOUNDS[0], m))
        return Parts(base.fpm, m, 1.0, 1.0, base.fpm * m)

    def _absent_from(self, view: View, season: int, team: int, tg) -> list[tuple[int, float]]:
        """Rotation players who sat a past game, with their usual minutes before it (box scores: the game is over)."""
        key = (season, team, tg.game_id)
        if key not in self._absent:
            before = view.before(tg.date)
            self._absent[key] = _rotation(before, season, view.absentees(season, team, tg))
        return self._absent[key]


def _rotation(view: View, season: int, players) -> list[tuple[int, float]]:
    out = []
    for q in players:
        gs = view.games(q, season)
        if len(gs) >= 3 and (m := fmean(g.minutes for g in gs[-10:])) >= ROTATION:
            out.append((q, m))
    return out


def _near(a: int | None, b: int | None) -> bool:
    return a is not None and b is not None and abs(a - b) <= 1


def fit(hist: History, seasons: tuple[int, ...], horizon: str = "next_day") -> dict[str, float]:
    """Least-squares weights on every game of `seasons` (players with MIN_PRIOR+ games before the cut-off), with what
    the horizon knows (engine/backtest.cutoff, known_at_cutoff)."""
    model, X, y = MinutesProjection(), [], []
    day, view = None, None
    for s in seasons:
        for t, a in hist.outcomes(s):
            if (cut := cutoff(t, horizon)) != day:
                day, view = cut, hist.view(cut)
            if len(view.games(t.player_id, s)) < MIN_PRIOR:
                continue
            X.append([1.0, *model.features(view, known_at_cutoff(view, t) if horizon == "week" else t)])
            y.append(a.minutes)
    w = np.linalg.lstsq(np.array(X), np.array(y), rcond=None)[0]
    return dict(zip(("base", *FEATURES), (round(float(v), 4) for v in w)))
