import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.formatting import BELOW_BAR, top_streams_lines  # noqa: E402
from agents.waiver_scout import Asset, Move  # noqa: E402


def mv(name, gain, status="FREEAGENT"):
    add = Asset(name, {"UT"}, 25, {}, status=status)
    return Move(add, Asset("Suggs", {"UT"}, 24, {}), gain, 1, 0, 0)


def test_top_streams_marks_below_bar_and_shows_cutoff(top5):
    good, meh = mv("Good", 12.0), mv("Meh", 3.0, "WAIVERS")
    rep = SimpleNamespace(top_streams=[good, meh], worth=[good], days=lambda a: "Thu")
    week = SimpleNamespace(ranked=[1] * 10, my_rank=2, cutoff_gap=72.0)
    out = top_streams_lines(rep, week, short=True)
    assert BELOW_BAR not in out[0] and "+12.0 this week" in out[0]
    assert out[1].startswith("Meh (W) for Suggs") and BELOW_BAR in out[1]
    assert out[-1] == "Top-5 cutoff: we project #2, +72 over #6."


def test_no_streams_no_lines():
    assert top_streams_lines(SimpleNamespace(top_streams=[], worth=[])) == []
