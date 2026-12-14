"""Per-game projections under OUR scoring.

v2: ESPN's projected split is a preseason-style prior and can be badly stale
(Gobert: projected 34.3 FP/G vs 23.7 actual over 22 games). So:
  form     = 0.6 * season FP/G + 0.4 * L15 FP/G    (actual production, recency-weighted)
  expected = w * ESPN projected + (1 - w) * form,   w = PRIOR_GAMES / (PRIOR_GAMES + GP)
The projection matters early in the season and fades as real games accumulate
(w = 0.19 at 22 GP). With no ESPN projection, expected = form.
"""
from .models import PlayerView

UNAVAILABLE = {"OUT", "SUSPENSION", "INJURY_RESERVE"}
# Day-to-day players might sit. Discount them so a healthy player of similar value wins the slot.
STATUS_WEIGHT = {"DAY_TO_DAY": 0.75, "QUESTIONABLE": 0.75, "DOUBTFUL": 0.25}
PRIOR_GAMES = 5.0
SEASON_W, L15_W = 0.6, 0.4


def form_fp(v: PlayerView) -> float | None:
    if v.fpg_season is not None and v.fpg_l15 is not None:
        return SEASON_W * v.fpg_season + L15_W * v.fpg_l15
    return v.fpg_season if v.fpg_season is not None else v.fpg_l15


def per_game_fp(v: PlayerView) -> float:
    """Expected FP for one game played, before availability."""
    form = form_fp(v)
    if v.fpg_proj is None:
        return form or 0.0
    if form is None:
        return v.fpg_proj
    w = PRIOR_GAMES / (PRIOR_GAMES + max(v.gp, 0))
    return w * v.fpg_proj + (1 - w) * form


def expected_fp(v: PlayerView) -> float:
    """Expected FP for a scheduled game, after injury status."""
    if v.injury in UNAVAILABLE:
        return 0.0
    return per_game_fp(v) * STATUS_WEIGHT.get(v.injury, 1.0)
