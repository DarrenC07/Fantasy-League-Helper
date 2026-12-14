import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.lineup_optimizer import Candidate, changes_vs_current, optimize  # noqa: E402

PG = {"PG", "G", "UT"}
SG = {"SG", "G", "UT"}
SF = {"SF", "F", "UT"}
PF = {"PF", "F", "UT"}
C = {"C", "UT"}
PFC = {"PF", "C", "F", "UT"}


def cand(name, elig, value, slot="BE", locked=False):
    return Candidate(name, elig, value, slot, locked)


def test_fills_all_ten_when_possible():
    cands = [cand("pg1", PG, 40), cand("pg2", PG, 35), cand("sg1", SG, 30), cand("sg2", SG, 25),
             cand("sf1", SF, 30), cand("sf2", SF, 20), cand("pf1", PF, 30), cand("pf2", PF, 22),
             cand("c1", C, 28), cand("c2", C, 21), cand("pg3", PG, 10)]
    best = optimize(cands)
    assert len(best.starters) == 10
    assert best.bench_with_games == ["pg3"]
    assert best.projected == sum(c.value for c in cands) - 10


def test_eligibility_beats_raw_value():
    # Only one C-eligible player: he must take C even though a PG is worth more.
    cands = [cand(f"pg{i}", PG, 50 - i) for i in range(9)] + [cand("c1", C, 5)]
    best = optimize(cands)
    assert best.starters["c1"] in ("C", "UT")
    # 9 PGs can fill PG, G, 3x UT at most = 5 starters; plus C = 6 starters.
    assert len(best.starters) == 6


def test_locked_player_keeps_slot_and_blocks_it():
    cands = [cand("locked_c", C, 30, slot="C", locked=True), cand("c2", C, 40)]
    best = optimize(cands)
    assert best.starters["locked_c"] == "C"
    assert best.starters["c2"] == "UT"
    assert best.projected == 40  # locked player's points are already in the box score


def test_idle_starter_left_alone_when_slot_uncontested():
    cands = [cand("idle", PG, 0, slot="PG")]
    best = optimize(cands)
    assert best.projected == 0
    assert changes_vs_current(cands, best) == []


def test_changes_vs_current_ignores_equivalent_lineup():
    cands = [cand("a", PFC, 30, slot="PF"), cand("b", PFC, 30, slot="C")]
    best = optimize(cands)
    assert changes_vs_current(cands, best) == []


def test_changes_flag_benched_player_with_game():
    # Bench player can only play PG, so the idle starter must give up PG.
    cands = [cand("idle", PG, 0, slot="PG"), cand("bench", {"PG"}, 30, slot="BE")]
    moves = {m.player: m.to_slot for m in changes_vs_current(cands, optimize(cands))}
    assert moves == {"bench": "PG", "idle": "BE"}


def test_bench_player_uses_open_flex_before_displacing():
    cands = [cand("idle", PG, 0, slot="PG"), cand("bench", PG, 30, slot="BE")]
    moves = {m.player: m.to_slot for m in changes_vs_current(cands, optimize(cands))}
    assert moves.keys() == {"bench"} and moves["bench"] in ("G", "UT")


def test_lineup_proposal_title_and_stable_id():
    from datetime import datetime

    from agents.lineup_optimizer import LineupPlan, SlotChange
    tip = datetime(2026, 12, 10, 19)
    cands = [cand("hart", SG, 31, "BE"), cand("nem", PG | SG, 28, "SG"), cand("black", PG, 27, "UT")]
    best = optimize(cands)
    moves = [SlotChange("hart", "BE", "SG", 31), SlotChange("nem", "SG", "PG", 28), SlotChange("black", "UT", "BE", 27)]
    plan = LineupPlan(52, None, [tip], cands, best, 100.0, moves, {n: tip for n in ("hart", "nem", "black")},
                      [], [])
    p = plan.proposal()
    assert p.title.endswith("start hart; bench black; move nem SG->PG")
    assert p.closes_at == tip and p.kind == "lineup"
    reordered = LineupPlan(52, None, [tip], cands, best, 90.0, list(reversed(moves)),
                           plan.tips_by_player, [], [])
    assert reordered.proposal().id == p.id  # same move, different numbers/order -> same id
