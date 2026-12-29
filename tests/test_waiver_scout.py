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


# ---------------- live day + actual form (Dec 14: Kevin Porter Jr. over Kuminga at 21:15) ----------------

def _view(name, gp, season, l15, proj):
    from core.models import PlayerView
    return PlayerView(name, "X", "PG", ["PG"], "BE", "ACTIVE", gp, 30.0, season, None, l15, None, proj, None, None)


def test_tipped_game_does_not_count_as_usable():
    from agents.waiver_scout import playable
    live = datetime(2026, 12, 14, 21, 15)
    fa = Asset("fa", UT, 25, {56: datetime(2026, 12, 14, 19), 57: datetime(2026, 12, 15, 19)}, status="FREEAGENT")
    nbp = {56: live, 57: datetime.min}
    assert [p for p in (56, 57) if playable(fa, p, nbp)] == [57]
    roster = [a(f"r{i}", 20, [52]) for i in range(3)]
    m = evaluate(roster, [fa], [56, 57], nbp, 58)[0]
    assert m.add_games == 1


def test_stream_must_also_clear_the_bar_on_actual_form():
    from agents.waiver_scout import form_move, worth
    # Prior-heavy add: 5 GP, ESPN projects 33 but he has produced 17.6; the drop produces 27.4.
    add = Asset("kpj", UT, 25.4, {54: TIP, 55: TIP, 56: TIP}, status="FREEAGENT",
                view=_view("kpj", 5, 17.6, 17.6, 33.0))
    # Live numbers: the add has 3 games left, Kuminga 2; nine 30-FP starters play every day (one open slot).
    drop = Asset("kuminga", UT, 26.4, {54: TIP, 56: TIP}, view=_view("kuminga", 25, 27.4, 27.4, 26.0))
    roster = [drop] + [a(f"r{i}", 30, [54, 55, 56]) for i in range(9)]
    nbp = {54: PAST, 55: PAST, 56: PAST}
    m = evaluate(roster, [add], [54, 55, 56], nbp, 60)[0]
    assert m.drop.name == "kuminga" and round(m.week_gain, 1) == 23.4   # 3 x 25.4 - 2 x 26.4: looks like a stream
    fm = form_move(roster, m, [54, 55, 56], nbp, 60, None)
    assert fm.week_gain < 0                       # ~3 x 17.6 - 2 x 27.4 on what they have produced
    assert worth(m, None) and not worth(m, fm)    # ...but not on what he has actually produced
    good = Asset("real", UT, 25.0, {54: TIP, 55: TIP, 56: TIP}, status="FREEAGENT",
                 view=_view("real", 20, 25.0, 25.0, 24.0))
    m2 = evaluate(roster, [good], [54, 55, 56], nbp, 60)[0]
    assert worth(m2, form_move(roster, m2, [54, 55, 56], nbp, 60, None))


def test_form_move_drops_by_name_when_the_roster_was_rebuilt():
    from dataclasses import replace

    from agents.waiver_scout import form_move
    add = Asset("a", UT, 25.0, {54: TIP}, status="FREEAGENT", view=_view("a", 20, 25.0, 25.0, 25.0))
    drop = Asset("d", UT, 20.0, {54: TIP}, view=_view("d", 20, 20.0, 20.0, 20.0))
    roster = [drop] + [a(f"r{i}", 30, [54]) for i in range(9)]
    m = evaluate(roster, [add], [54], {54: PAST}, 60)[0]
    rebuilt = [replace(x) for x in roster]          # same players, new objects (run_scout rebuilds the roster)
    assert m.week_gain == 5 and form_move(rebuilt, m, [54], {54: PAST}, 60, None).week_gain == 5


def test_claim_text_shows_our_live_waiver_position():
    from agents.waiver_scout import claim_text
    t = claim_text(datetime(2026, 12, 16, 3), "Charles Bassey", 8, 10, "ET")
    assert "processes Wed Dec 16 03:00 ET; we're #8 of 10 in waiver order" in t and "keep Charles Bassey" in t
    assert "we're" not in claim_text(datetime(2026, 12, 16, 3), "X", None, 10, "ET")


# ---------------- rosters lock at the day's first tip, whoever plays in it ----------------

def test_a_free_agent_with_a_late_game_has_to_be_added_before_the_days_first_tip(monkeypatch):
    from dataclasses import replace

    from agents import waiver_scout as ws
    from core import league_settings as ls
    from core.timing import decision_window
    from tests import fake_league as fl
    from tests.fake_league import TARGET, at, player
    late, drop = player(21, "Late Guard", 5, 28), player(5, "Deep Guard", 3, 5)         # his games tip at 22:30
    lg = fl.league([drop], [player(11, "Rival Guard", 2, 25)], [late])
    lg.player_info = lambda **k: []
    v = _view("x", 20, 28.0, 28.0, 28.0)
    add = Asset("Late Guard", UT, 28, {TARGET: at(TARGET, "22:30")}, status="FREEAGENT", view=v, player_id=21)
    m = Move(add, Asset("Deep Guard", UT, 5, {}, view=v, player_id=5), 28.0, 1, 100.0, 0.0)
    monkeypatch.setattr(ws, "scout_moves", lambda *a, **k: ([m], [TARGET], [add], ws.Replacement()))
    monkeypatch.setattr(ws, "roster_assets", lambda *a: [m.drop])
    monkeypatch.setattr(ws, "form_move", lambda roster, mv, *a: mv)
    monkeypatch.setattr("agents.lineup_optimizer.healthy_on_ir", lambda *a: [])

    def closes(**settings):
        ls.activate(replace(fl.SETTINGS, **settings))
        now = at(TARGET, "18:00")
        (p,) = ws.run_scout(lg, lg.teams[0], 2027, decision_window(lg, now), now).proposals
        assert f"{p.closes_at:%H:%M}" in p.how
        return p.closes_at
    assert closes() == at(TARGET, "19:00")
    assert closes(roster_lock="INDIVIDUAL_GAME") == at(TARGET, "22:30")
