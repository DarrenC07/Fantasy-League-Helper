import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.models import PlayerView  # noqa: E402
from core.projection import expected_fp, per_game_fp  # noqa: E402


def pv(season, l15, proj, gp, injury="ACTIVE"):
    return PlayerView("x", "T", "C", ["C"], "BE", injury, gp, 30.0, season, None, l15, None, proj, None, None)


def test_stale_projection_fades_with_games():
    # Gobert-like: 22 GP at 23.7, L15 27.3, ESPN still projects 34.3.
    gobert = per_game_fp(pv(23.7, 27.3, 34.3, 22))
    # Black-like: 17 GP at 31.9, slumping L15 20.0 (back injury), projected 28.2.
    black = per_game_fp(pv(31.9, 20.0, 28.2, 17))
    assert 26 < gobert < 28 and black > gobert


def test_early_season_leans_on_projection():
    assert abs(per_game_fp(pv(10.0, 10.0, 30.0, 1)) - 26.67) < 0.01  # w = 5/6


def test_no_projection_uses_form():
    assert per_game_fp(pv(15.1, 34.5, None, 14)) == 0.6 * 15.1 + 0.4 * 34.5  # Dieng: hot streak tempered


def test_out_is_zero_dtd_discounted():
    assert expected_fp(pv(30, 30, 30, 10, "OUT")) == 0
    assert abs(expected_fp(pv(30, 30, 30, 10, "DAY_TO_DAY")) - 22.5) < 1e-9
