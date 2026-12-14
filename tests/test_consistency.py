import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.consistency import consistency, game_log  # noqa: E402


def line(pts, fgm, fga, stl=0, blk=0, ast=0, reb=0, to=0, mins=30):
    return {"total": {"PTS": pts, "FGM": fgm, "FGA": fga, "FTM": 0, "FTA": 0, "3PM": 0, "REB": reb,
                      "AST": ast, "STL": stl, "BLK": blk, "TO": to, "MIN": mins}, "applied_total": None}


def test_low_scorer_can_beat_volume_scorer():
    # Volume scorer: 30 pts on 12-30 FG, 4 TO.  Defender: 8 pts on 4-6, 3 stl, 2 blk, 5 ast, 8 reb.
    scorer = SimpleNamespace(stats={"1": line(30, 12, 30, to=4)})
    defender = SimpleNamespace(stats={"1": line(8, 4, 6, stl=3, blk=2, ast=5, reb=8)})
    s = game_log(scorer, 2027)[0].fp    # 24-30+30-8 = 16
    d = game_log(defender, 2027)[0].fp  # 8-6+8+8+10+12+8 = 48
    assert (s, d) == (16, 48)


def test_dnp_and_split_keys_ignored():
    p = SimpleNamespace(stats={"2027_total": line(10, 4, 8), "5": line(0, 0, 0, mins=0), "6": line(10, 4, 8)})
    assert [g.period for g in game_log(p, 2027)] == [6]


def test_steady_vs_volatile_same_mean():
    def player(fps):
        # PTS only, FG neutral: FP == PTS
        return SimpleNamespace(stats={str(i): line(f, 0, 0) for i, f in enumerate(fps, 1)})
    steady = consistency(game_log(player([28, 30, 32, 29, 31, 30]), 2027))
    wild = consistency(game_log(player([5, 55, 10, 50, 8, 52]), 2027))
    assert steady.mean == wild.mean == 30
    assert steady.label == "steady" and wild.label == "volatile"
    assert steady.floor > wild.floor
