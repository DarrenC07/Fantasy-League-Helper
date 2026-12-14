import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.proposal import Proposal, proposal_id  # noqa: E402


def make(move, week=1.0, why="x"):
    return Proposal("add_drop", move, "t", why, week, 2.0, "g", datetime(2026, 12, 10, 19))


def test_id_is_stable_and_ignores_numbers_and_text():
    move = {"add": "A", "add_id": 1, "drop": "B", "drop_id": 2, "via": "free_agent"}
    assert make(move).id == make(dict(move), week=99.0, why="other").id
    assert len(make(move).id) == 10


def test_key_order_does_not_matter():
    a = {"add": "A", "drop": "B"}
    b = {"drop": "B", "add": "A"}
    assert proposal_id("add_drop", a) == proposal_id("add_drop", b)


def test_different_moves_or_kinds_differ():
    a = {"add": "A", "drop": "B"}
    assert proposal_id("add_drop", a) != proposal_id("add_drop", {"add": "A", "drop": "C"})
    assert proposal_id("add_drop", a) != proposal_id("trade", a)


def test_round_trip_dict():
    p = make({"add": "A", "drop": "B"})
    q = Proposal.from_dict(p.to_dict())
    assert q == p and q.id == p.id


def test_unknown_kind_rejected():
    with pytest.raises(ValueError):
        Proposal("bogus", {}, "t", "w", None, None, "", None)
