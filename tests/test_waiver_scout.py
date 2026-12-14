import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.waiver_scout import Asset, Move, evaluate  # noqa: E402

PAST = datetime(2026, 12, 1)          # "now" for the window: nothing in periods 52+ locked
TIP = datetime(2026, 12, 10, 19)
UT = {"PG", "SG", "SF", "PF", "C", "G", "F", "UT"}  # eligible anywhere: isolates the slot-count logic


def a(name, fp, periods, status="ROSTER", available_from=0, slot="BE"):
    return Asset(name, UT, fp, {p: TIP for p in periods}, slot, available_from, status)


NOW = {52: PAST, 54: PAST, 55: PAST}


def full_thursday_roster():
    # 12 players all playing Thu (52); only 2 play Sat (54).
    return [a(f"r{i}", 30 - i, [52, 54] if i < 2 else [52]) for i in range(12)]


def test_thursday_only_streamer_worth_little_when_slots_full():
    roster = full_thursday_roster()
    thu_only = a("thu_streamer", 25, [52], "FREEAGENT")
    sat_only = a("sat_streamer", 25, [54], "FREEAGENT")
    moves = {m.add.name: m for m in evaluate(roster, [thu_only, sat_only], [52, 54], NOW, 52)}
    # Sat has 8 open slots: full value. Thu: only displaces the 10th starter (21) -> +4.
    assert moves["sat_streamer"].week_gain == 25
    assert moves["thu_streamer"].week_gain == 25 - 21


def test_drop_choice_protects_rest_of_season_value():
    # Two drop options give the same weekly gain; keep the one with more games left.
    roster = [a("star", 40, [52, 54, 60, 61, 62]), a("scrub_a", 5, [52]),
              a("scrub_b", 5, [52, 60, 61, 62, 63, 64])]
    fa = a("fa", 20, [54], "FREEAGENT")
    m = evaluate(roster, [fa], [52, 54], NOW, 52)[0]
    assert m.drop.name == "scrub_a"
    assert m.week_gain == 20 - 5  # FA's Sat game minus scrub_a's lost Thu game


def test_waiver_player_only_counts_after_clearing():
    roster = [a("r", 10, [52])]
    w = a("waiver_guy", 30, [52, 54], "WAIVERS", available_from=54)
    m = evaluate(roster, [w], [52, 54], NOW, 52)[0]
    # Thu game doesn't count (still on waivers); Sat +30, minus r's lost Thu game (10).
    assert m.add_games == 1 and m.week_gain == 30 - 10


def test_rest_of_season_breaks_near_ties_in_weekly_gain():
    roster = full_thursday_roster()
    stream = a("stream", 26, [54], "FREEAGENT")                       # Sat only, no future games
    keeper = a("keeper", 24, [54, 60, 61, 62, 63], "FREEAGENT")       # Sat + real future value
    moves = evaluate(roster, [stream, keeper], [52, 54], NOW, 56)
    assert [m.add.name for m in moves][0] == "keeper"
    assert moves[0].week_gain < max(m.week_gain for m in moves)  # gave up a little this week


def test_no_move_when_nothing_helps():
    roster = [a(f"r{i}", 30, [52]) for i in range(10)]
    assert evaluate(roster, [a("meh", 5, [52], "FREEAGENT")], [52], {52: PAST}, 52) == []


# ---------------- replacement level for ROS ----------------

from types import SimpleNamespace  # noqa: E402

from agents.waiver_scout import Replacement  # noqa: E402

GUARD = {"PG", "SG", "G", "UT"}
CTR = {"C", "UT"}
ROS = [60, 61, 62, 63]  # periods after the matchup (ros_from=56)


def fa(name, fp, elig, periods, status="FREEAGENT", gp=10):
    x = Asset(name, elig, fp, {p: TIP for p in periods}, "BE", 0, status)
    x.view = SimpleNamespace(gp=gp)
    return x


def test_replacement_uses_best_compatible_free_agent_only():
    pool = [fa("guard_fa", 20, GUARD, ROS), fa("big_fa", 30, CTR, ROS),
            fa("waiver_guard", 40, GUARD, ROS, status="WAIVERS"),   # not immediately available
            fa("tiny_sample", 50, GUARD, ROS, gp=2)]                 # under MIN_GP
    r = Replacement.from_pool(pool, 56)
    guard = Asset("Suggs", GUARD, 25, {p: TIP for p in ROS})
    assert r.level(guard) == (80.0, "guard_fa")
    assert r.level(guard, {"guard_fa"}) == (0.0, None)


def test_drop_cost_is_over_replacement_and_floored():
    pool = [fa("guard_fa", 20, GUARD, ROS)]
    r = Replacement.from_pool(pool, 56)
    roster = [a(f"r{i}", 30, [52]) for i in range(9)] + [
        Asset("suggs", GUARD, 25, {52: TIP, **{p: TIP for p in ROS}})]
    stream = fa("stream", 28, CTR, [54])
    m = next(m for m in evaluate(roster, [stream], [52, 54], NOW, 56, repl=r) if m.drop.name == "suggs")
    assert m.ros_drop == 100 and m.repl_drop == 80 and m.repl_drop_name == "guard_fa"
    assert m.drop_cost == 20 and m.ros_delta == -20  # stream has no ROS games
    below = Asset("scrub", GUARD, 10, {p: TIP for p in ROS})
    assert Replacement.from_pool(pool, 56).level(below)[0] > 40  # 80 > his 40: dropping him costs 0
    m2 = Move(stream, below, 1.0, 1, 0, 40, repl_drop=80)
    assert m2.drop_cost == 0


def test_add_value_excludes_himself_from_replacement():
    pool = [fa("good", 30, GUARD, [54] + ROS), fa("ok", 20, GUARD, ROS)]
    r = Replacement.from_pool(pool, 56)
    roster = [a(f"r{i}", 30, [52]) for i in range(9)] + [Asset("drop", CTR, 5, {52: TIP})]
    m = next(m for m in evaluate(roster, [pool[0]], [52, 54], NOW, 56, repl=r))
    assert m.repl_add_name == "ok" and m.vor_add == 120 - 80


def test_no_replacement_means_raw_ros():
    roster = [a("r", 10, [52, 60])]
    m = evaluate(roster, [a("x", 20, [52, 60, 61], "FREEAGENT")], [52], {52: PAST}, 56)[0]
    assert m.ros_delta == m.ros_add - m.ros_drop
