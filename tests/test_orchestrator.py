import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.orchestrator import (UnknownProposal, find_proposal, read_decisions,  # noqa: E402
                                 record_decision)
from core.proposal import Proposal  # noqa: E402


def write_props(d: Path, day: str, props):
    (d / f"{day}.proposals.json").write_text(
        json.dumps({"generated": day, "proposals": [p.to_dict() for p in props]}), encoding="utf-8")


def prop(add="A", drop="B"):
    return Proposal("add_drop", {"add": add, "drop": drop, "via": "free_agent"}, f"ADD {add}, DROP {drop}",
                    "why", 5.0, 40.0, drop, datetime(2026, 12, 10, 19))


def test_round_trip_approve_then_read(tmp_path):
    p = prop()
    write_props(tmp_path, "2026-12-08", [p])
    e = record_decision(p.id, "approve", "go", tmp_path, now=datetime(2026, 12, 8, 9))
    assert e["move"] == p.move and e["kind"] == "add_drop"
    record_decision(p.id, "reject", "", tmp_path)
    got = read_decisions(tmp_path)
    assert [d["decision"] for d in got] == ["approve", "reject"]
    assert got[0] == {"timestamp": "2026-12-08T09:00:00", "id": p.id, "kind": "add_drop", "move": p.move,
                      "decision": "approve", "note": "go", "closes_at": "2026-12-10T19:00:00"}


def test_unknown_id_writes_nothing(tmp_path):
    write_props(tmp_path, "2026-12-08", [prop()])
    with pytest.raises(UnknownProposal):
        record_decision("deadbeef00", "approve", "", tmp_path)
    assert not (tmp_path / "decisions.jsonl").exists()


def test_finds_id_in_older_report_newest_first(tmp_path):
    old, new = prop("A"), prop("C")
    write_props(tmp_path, "2026-12-07", [old])
    write_props(tmp_path, "2026-12-08", [new])
    assert find_proposal(old.id, tmp_path).move == old.move


def test_hand_edited_proposal_is_refused(tmp_path):
    p = prop()
    d = p.to_dict()
    d["move"]["drop"] = "Someone Else"  # id no longer matches contents
    (tmp_path / "2026-12-08.proposals.json").write_text(json.dumps({"proposals": [d]}), encoding="utf-8")
    with pytest.raises(UnknownProposal):
        find_proposal(p.id, tmp_path)


def test_bad_decision_word(tmp_path):
    write_props(tmp_path, "2026-12-08", [prop()])
    with pytest.raises(ValueError):
        record_decision(prop().id, "maybe", "", tmp_path)
