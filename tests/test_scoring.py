import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.scoring import fantasy_points, fp_per_minute  # noqa: E402

LINE = {"FGM": 10, "FGA": 20, "FTM": 5, "FTA": 6, "3PM": 2, "REB": 8,
        "AST": 6, "STL": 2, "BLK": 1, "TO": 3, "PTS": 27, "MIN": 36}


def test_hand_computed_line():
    # 20-20+5-6+2+8+12+8+4-6+27
    assert fantasy_points(LINE) == 54


def test_ignores_unscored_stats():
    assert fantasy_points({**LINE, "OREB": 5, "PF": 4, "3PA": 9}) == 54


def test_empty_is_none():
    assert fantasy_points(None) is None
    assert fantasy_points({}) is None


def test_fp_per_minute():
    assert fp_per_minute(LINE) == 54 / 36
    assert fp_per_minute({**LINE, "MIN": 0}) is None
