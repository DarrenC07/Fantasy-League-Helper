"""engine.moves and engine.move_replay on synthetic boards (no network, no real store)."""
import json
from datetime import datetime

import pytest

from engine import move_replay as mr
from engine import moves as mv
from engine import store
from engine.availability import Avail, StreakTable
from engine.backtest import Pred
from engine.history import TeamGame
from engine.lineup import Outlook

DAYS = ["2026-12-14", "2026-12-15", "2026-12-16"]
SLOTS = ("PG", "C", "UT")
G, C, ANY = frozenset({"PG", "UT"}), frozenset({"C", "UT"}), frozenset({"PG", "C", "UT"})


def look(pid, fp, p=1.0, game=True, source="streak 0"):
    tg = TeamGame(1, 2027, DAYS[0], "", 1, 1, 2, True, False) if game else None
    return Outlook(pid, tg, Avail(p, source, True), Pred(fp, 30.0), fp * 0.5)


def board(roster, pool, fp, per_game=None, games=None, cap=3, ir_slots=1, days=DAYS):
    """fp: player -> FP per day (same every day; None = no game)."""
    outlooks = {d: {pid: (look(pid, f) if f is not None else look(pid, 0, game=False)) for pid, f in fp.items()}
                for d in days}
    per_game = per_game or {pid: (f or 0.0) for pid, f in fp.items()}
    games = games or {pid: 40 for pid in fp}
    return mv.Board(days[0], list(days), SLOTS, roster, pool, outlooks, per_game, games, cap, ir_slots)


def r(pid, elig=ANY, slot="BE", tag=None, fpg=20.0, gp=20, **kw):
    return mv.Asset(pid, f"Player {pid}", elig, slot, "ROSTER", DAYS[0], tag, fpg=fpg, gp=gp, **kw)


def fa(pid, elig=ANY, fpg=20.0, gp=20, status="FREEAGENT", avail=DAYS[0]):
    return mv.Asset(pid, f"Free {pid}", elig, "FA", status, avail, "ACTIVE", fpg=fpg, gp=gp)


def test_week_gain_is_lineup_aware():
    # Three starters already fill the slots: a 15-FP add can only replace the weakest (10) -> +5 a day.
    b = board([r(1), r(2), r(3)], [fa(9)], {1: 30, 2: 25, 3: 10, 9: 15})
    res = mv.evaluate(b, 0.25, min_score=-1e9)
    m = res.best_by_add[0]
    assert m.drop.player_id == 3 and m.week_gain == pytest.approx(5 * len(DAYS))
    # An add with no game this week only costs the drop's games (10 a day).
    b = board([r(1), r(2), r(3)], [fa(9)], {1: 30, 2: 25, 3: 10, 9: None}, per_game={1: 30, 2: 25, 3: 10, 9: 15})
    assert mv.evaluate(b, 0.25, min_score=-1e9).best_by_add[0].week_gain == pytest.approx(-30)


def test_drop_costs_full_weight_and_add_is_discounted():
    # Replacement level = best compatible FA other than the add (Free 8: 12/game). Drop 3 is 14/game: 2 over.
    b = board([r(1), r(2), r(3, fpg=14)], [fa(9, fpg=18), fa(8, fpg=12)], {1: 30, 2: 25, 3: 14, 9: 18, 8: 12},
              games={1: 40, 2: 40, 3: 40, 9: 40, 8: 40})
    m = next(x for x in mv.evaluate(b, 0.25, min_score=-1e9).best_by_add if x.add.player_id == 9)
    assert m.drop.player_id == 3
    assert m.drop_cost == pytest.approx(2 * 40) and m.ros_add == pytest.approx(6 * 40)
    assert m.score == pytest.approx(m.week_gain + 0.25 * 240 - 1.0 * 80)


def test_protected_player_is_never_dropped():
    # Player 3 (actual 26 FP/G) is 3+ over the best FA at his positions (20): protected even if projected low.
    b = board([r(1, fpg=30), r(2, fpg=30), r(3, fpg=26)], [fa(9, fpg=20)], {1: 30, 2: 30, 3: 5, 9: 20})
    assert mv.protected(b, b.roster[2])
    assert all(m.drop is None or m.drop.player_id != 3 for m in mv.evaluate(b, 0.25, min_score=-1e9).best_by_add)
    # Too few games to judge: protected; out for the season: never protected.
    assert mv.protected(b, r(4, fpg=10, gp=1))
    assert not mv.protected(b, r(5, fpg=40, out_for_season=True))


def test_ir_before_any_drop():
    out = r(3, tag="OUT", expected_return="2027-01-10")
    b = board([r(1), r(2), out], [fa(9)], {1: 30, 2: 25, 3: 0, 9: 15}, ir_slots=1)
    m = mv.evaluate(b, 0.25, min_score=-1e9).best_by_add[0]
    assert m.kind == "ir_add" and m.drop is None and m.to_ir.player_id == 3
    p = mv.proposal(m, 70, datetime(2026, 12, 14, 19))
    assert p.kind == "ir" and p.move["action"] == "ir_add" and p.move["to_ir_id"] == 3 and p.move["add_id"] == 9


def test_healthy_on_ir_is_fixed_first():
    hurt = r(4, slot="IR", tag="ACTIVE")
    out = r(3, tag="OUT")
    b = board([r(1), r(2), out, hurt], [fa(9)], {1: 30, 2: 25, 3: 0, 4: 20, 9: 15}, ir_slots=1)
    res = mv.evaluate(b, 0.25, min_score=-1e9)
    assert [h.player_id for h in res.healthy_on_ir] == [4]
    (fix,) = res.ir_fixes
    assert fix.kind == "activate_swap" and fix.to_ir.player_id == 3
    p = mv.proposal(fix, 70, None)
    assert p.move["action"] == "activate_swap" and p.move["activate_id"] == 4
    # No tag known (history before the recorder): not judged healthy.
    b = board([r(1), r(2), r(3), r(4, slot="IR")], [fa(9)], {1: 30, 2: 25, 3: 10, 4: 20, 9: 15})
    assert mv.evaluate(b, 0.25).healthy_on_ir == []


def test_activate_drop_when_no_out_player():
    b = board([r(1), r(2), r(3, fpg=6), r(4, slot="IR", tag="DAY_TO_DAY")], [fa(9, fpg=5)],
              {1: 30, 2: 25, 3: 6, 4: 20, 9: 5})
    (fix,) = mv.evaluate(b, 0.25).ir_fixes
    assert fix.kind == "activate_drop" and fix.drop.player_id == 3
    p = mv.proposal(fix, 70, None)
    assert p.kind == "ir" and p.move["action"] == "activate_drop" and p.move["drop_id"] == 3


def test_bar_and_open_spot():
    b = board([r(1), r(2)], [fa(9)], {1: 30, 2: 25, 9: 3}, cap=3, per_game={1: 30, 2: 25, 9: 0})
    res = mv.evaluate(b, 0.25, min_score=20)
    assert res.moves == [] and res.best_by_add[0].kind == "add"          # +9 week: below the bar
    res = mv.evaluate(b, 0.25, min_score=0)
    m = res.moves[0]
    assert m.drop is None and m.week_gain == pytest.approx(9)
    p = mv.proposal(m, 70, None)
    assert p.kind == "add_drop" and "drop_id" not in p.move and p.give_up.startswith("Nothing")


def test_waiver_add_counts_from_its_clear_day():
    # (no free agent sets a level, so only a player under PROTECT_MARGIN FP/G may be dropped)
    b = board([r(1), r(2), r(3, fpg=2)], [fa(9, avail=DAYS[1], status="WAIVERS")], {1: 30, 2: 25, 3: 10, 9: 15})
    m = mv.evaluate(b, 0.25, min_score=-1e9).best_by_add[0]
    assert m.week_gain == pytest.approx(5 * 2) and m.add_games == 2


def test_ros_weight_by_standings():
    pts = {1: 20, 2: 18, 3: 14, 4: 12, 5: 10}       # 3 playoff teams; first out = team 4 (12)
    assert mv.ros_weight(pts, 1, 3)[0] == 0.40      # +8 points = 4 weeks clear: safe
    assert mv.ros_weight(pts, 3, 3)[0] == 0.25      # +2 points = 1 week: normal
    assert mv.ros_weight(pts, 4, 3)[0] == 0.15      # outside: bubble or below
    assert mv.ros_weight({1: 13, 2: 12}, 1, 1)[0] == 0.15                 # half a week clear: bubble
    assert mv.ros_weight(pts, 1, 3, weeks_left=2, before_deadline=False)[1].startswith("clinched")
    assert mv.ros_weight({}, 1, 3)[0] == 0.25


def test_per_game_value_streaks():
    t = StreakTable({(0, 1): 0.9, (0, 0): 0.8}, {}, (2026,))
    star = r(1, fpg=30)
    assert mv.per_game_value(look(1, 30, p=0.05, source="streak 6+"), t, star) == pytest.approx(0.9 * 30)
    fringe = r(2, fpg=10)
    assert mv.per_game_value(look(2, 10, p=0.1, source="streak 6+"), t, fringe) == pytest.approx(0.1 * 10)
    free = fa(3, fpg=30)            # a free agent keeps the streak risk whatever his tier
    assert mv.per_game_value(look(3, 30, p=0.05, source="streak 6+"), t, free) == pytest.approx(0.05 * 30)
    assert mv.per_game_value(look(4, 30), t, r(4, out_for_season=True)) == 0.0


def test_ros_games_start_at_return():
    sched = ["2026-12-21", "2026-12-23", "2026-12-26", "2026-12-28"]
    assert len(mv.ros_game_dates(sched, "2026-12-20", None, None)) == 4
    assert len(mv.ros_game_dates(sched, "2026-12-20", None, "2026-12-26")) == 2
    assert len(mv.ros_game_dates(sched, "2026-12-20", "2026-12-23", None)) == 2


def test_standings_points_and_old_scout_picks(tmp_path):
    con = store.connect(tmp_path / "t.db")
    con.executemany("INSERT INTO matchups(season, matchup_id, matchup_period, home_id, away_id, home_total, "
                    "away_total, winner) VALUES(2027,?,?,?,?,?,?,?)",
                    [(1, 1, 1, 2, 100, 90, "HOME"), (2, 1, 3, 4, 80, 95, "AWAY"), (3, 2, 1, 3, 0, 0, "UNDECIDED")])
    con.executemany("INSERT INTO team_period_points(season, period, team_id, matchup_period, points) "
                    "VALUES(2027,1,?,1,?)", [(1, 100), (2, 90), (3, 80), (4, 95)])
    assert mr.standings_points(con, 2027, 2, top_n=2) == {1: 2, 2: 0, 3: 0, 4: 2}
    assert mr.standings_points(con, 2027, 2, top_n=0) == {1: 1, 2: 0, 3: 0, 4: 1}
    f = tmp_path / "2026-12-14.proposals.json"
    f.write_text(json.dumps([{"kind": "lineup", "move": {}},
                             {"kind": "add_drop", "move": {"add_id": 9, "drop_id": 3, "period": 56}},
                             {"kind": "add_drop", "move": {"add_id": 8, "drop_id": 2, "period": 56}}]))
    (tmp_path / "2026-12-14.alerts.proposals.json").write_text(
        json.dumps([{"kind": "add_drop", "move": {"add_id": 7, "drop_id": 1, "period": 57}}]))
    assert mr.old_scout_picks(tmp_path, {56: "2026-12-14", 57: "2026-12-15"}) == {"2026-12-14": (9, 3)}


def test_follow_ir_and_metrics():
    path = {1: "BE", 2: "IR", 3: "BE"}
    mr._follow_ir(path, {1: "IR", 2: "UT", 9: "BE"})
    assert path == {1: "IR", 2: "BE", 3: "BE"}
    tws = [mr.TeamWeek(2027, "2026-11-02", t, DAYS, 100.0, 100.0 + a, 10.0, 1, {"moves": 100.0 + e},
                       {"moves": 5.0}, {"moves": 2}) for t, a, e in [(1, 10, 20), (2, 0, 30), (3, 5, 10)]]
    m = mr.metrics(tws, ["moves"], base="moves")
    assert m["n_team_weeks"] == 3
    assert m["policies"]["actual"]["total"]["v"] == pytest.approx(5 + 10)
    assert m["policies"]["moves"]["total"]["v"] == pytest.approx(20 + 5)
    assert m["policies"]["moves"]["vs_actual"]["v"] == pytest.approx(10)
    assert m["policies"]["moves"]["per_add"] == pytest.approx(75 / 6)
    tws.append(mr.TeamWeek(2027, "2026-11-02", 4, DAYS, 100.0, None, None, 0))         # trade week: left out
    assert mr.metrics(tws, ["moves"])["n_team_weeks"] == 3


# ---------------- the drop a full roster forces ----------------

def test_forced_drop_is_the_lowest_long_run_value_unprotected_player():
    # 3 is worth least but protected (actual 26 FP/G vs the best free agent's 12); 2 is the cheapest of the rest.
    b = board([r(1, fpg=14), r(2, fpg=13), r(3, fpg=26)], [fa(9, fpg=12)], {1: 14, 2: 11, 3: 5, 9: 12})
    assert mv.forced_drop(b).player_id == 2
    assert mv.forced_drop(b, keep={2}).player_id == 1                       # the player just activated stays
    # Long-run value counts the games left, and a player out for the season is worth nothing.
    b = board([r(1, fpg=14), r(2, fpg=13), r(4, fpg=40, out_for_season=True)], [fa(9, fpg=12)],
              {1: 14, 2: 11, 4: 40, 9: 12})
    assert mv.forced_drop(b).player_id == 4


def test_forced_drop_when_everyone_is_protected_still_drops_someone():
    b = board([r(1, fpg=30), r(2, fpg=28)], [fa(9, fpg=5)], {1: 30, 2: 28, 9: 5})
    assert mv.forced_drop(b).player_id == 2
    assert mv.forced_drop(b, keep={1, 2}) is None


def test_two_healthy_players_on_ir_force_two_different_drops():
    b = board([r(1), r(2, fpg=6), r(3, fpg=7), r(4, slot="IR", tag="ACTIVE"), r(5, slot="IR", tag="ACTIVE")],
              [fa(9, fpg=5)], {1: 30, 2: 6, 3: 7, 4: 20, 5: 21, 9: 5}, ir_slots=2)
    fixes = mv.evaluate(b, 0.25).ir_fixes
    assert [f.kind for f in fixes] == ["activate_drop", "activate_drop"]
    assert {f.drop.player_id for f in fixes} == {2, 3}


def test_activation_is_proposed_even_when_every_cheap_drop_is_protected():
    # Seven actives, all well over the wire: the league still forces a drop, so say which one costs least.
    act = [r(i, fpg=20 + i) for i in range(1, 8)]
    b = board(act + [r(8, slot="IR", tag="ACTIVE", fpg=35)], [fa(9, fpg=5)],
              {**{i: 20 + i for i in range(1, 8)}, 8: 35, 9: 5}, cap=7)
    (fix,) = mv.evaluate(b, 0.25).ir_fixes
    assert fix.kind == "activate_drop" and fix.drop.player_id == 1
    assert any("protected" in n for n in fix.notes)


# ---------------- replay: paths stay within the roster cap ----------------

def cap_store(end_day: int = 7):
    """One team, cap 3: players 1, 2, 3 active and 4 on IR on Monday. On Wednesday the manager drops 3 and
    activates 4. Player 2 is worth the least by the engine's rule (10 FP/G; 3 scores 12); 9 is a free agent."""
    from tests.test_engine_lineup import NOW, day
    con = store.connect(":memory:")
    store.save_scoring(con, {"PTS": 1.0}, NOW, SLOTS)
    for pid in (1, 2, 3, 4, 9):
        con.execute("INSERT INTO players(player_id, name, norm_name, eligible_slots) VALUES (?,?,?,?)",
                    (pid, f"P{pid}", f"p{pid}", json.dumps([0, 4, 11])))
    pts = {1: 40, 2: 10, 3: 12, 4: 30, 9: 9}
    for i in range(14):
        d, gid, per = day(i), 100 + i, i + 1
        con.execute("INSERT INTO periods VALUES (2027, ?, ?, 1)", (per, d))
        con.execute("INSERT INTO nba_games VALUES (?, 2027, ?, ?, ?, 1, 2, 100, 90, 'STATUS_FINAL', 2)",
                    (gid, d, d + "T19:00:00", per))
        for pid, fp in pts.items():
            con.execute("INSERT INTO player_games VALUES (?, ?, 2027, 1, 1, 30.0, 1, ?, NULL, NULL)",
                        (pid, gid, json.dumps({"PTS": fp})))
        wed = i >= 9
        slots = {1: 0, 2: 4, 4: 11} if wed else {1: 0, 2: 4, 3: 11, 4: 13}
        for pid, slot in slots.items():
            con.execute("INSERT INTO fantasy_lineups VALUES (2027, ?, 10, ?, ?, NULL)", (per, pid, slot))
        con.execute("INSERT INTO team_period_points VALUES (2027, ?, 10, ?, 60)", (per, 1 if i < 7 else 2))
    return con


def test_replay_paths_drop_someone_when_a_mirrored_activation_overfills_the_roster():
    from engine.history import History
    from tests.test_engine_lineup import day
    con = cap_store()
    h = History.load(con, {"PTS": 1.0})
    monday, wed = day(7), day(9)
    pols = [mr.MovePolicy("quiet", min_score=1e9)]
    (tw,) = mr.replay(con, h, 2027, [monday], pols, table=StreakTable({}, {}, ()),
                      shape={"active_cap": 3, "ir_slots": 1, "playoff_teams": 1},
                      scripted={"script": {10: {monday: (9, None)}}})
    # Every path holds 1, 3, 4 from Wednesday on: 2 is the forced drop, the activated player stays.
    assert tw.forced == {"hold": [(wed, 2)], "quiet": [(wed, 2)], "script": [(wed, 2)]}
    assert tw.policy_moves["script"] == []                      # an add with no drop on a full roster can't be made
    want = 2 * (40 + 12 + 10) + 5 * (40 + 30 + 12)
    assert tw.hold_fp == want and tw.policy_fp["quiet"] == want and tw.policy_fp["script"] == want
    assert tw.actual_fp == 2 * (40 + 12 + 10) + 5 * (40 + 30 + 10)      # the manager's own drop, untouched


def test_a_week_with_a_trade_leaves_both_teams_out_of_the_comparison():
    from engine.history import History
    from tests.test_engine_lineup import day
    con = cap_store()
    # ESPN's trade messages name the teams in from_id / to_id only (for_team is empty).
    con.execute("INSERT INTO transactions VALUES ('m1', 't1', 2027, ?, 244, 3, NULL, 10, 20, NULL)",
                (day(8) + "T12:00:00",))
    h = History.load(con, {"PTS": 1.0})
    pols = [mr.MovePolicy("quiet", min_score=1e9)]
    kw = dict(table=StreakTable({}, {}, ()), shape={"active_cap": 3, "ir_slots": 1, "playoff_teams": 1})
    (tw,) = mr.replay(con, h, 2027, [day(7)], pols, **kw)
    assert tw.actual_fp is None and tw.actual_ros is None
    assert mr.metrics([tw], ["quiet"])["n_team_weeks"] == 0
    (before,) = mr.replay(con, h, 2027, [day(0)], pols, **kw)       # the week before the trade still counts
    assert before.actual_fp is not None


def test_an_injured_free_agent_sets_neither_the_replacement_nor_the_protected_level():
    from dataclasses import replace
    hurt = replace(fa(8, fpg=31), tag="OUT", expected_return="2027-01-10")
    b = board([r(1), r(2), r(3, fpg=26)], [fa(9, fpg=20), hurt], {1: 30, 2: 30, 3: 24, 9: 20, 8: 31})
    assert mv.protected(b, b.roster[2])                                 # 26 is 3+ over the best healthy one (20)
    assert mv.over_repl(b, mv._replacement(b), b.roster[2], set()) == (pytest.approx((24 - 20) * 40), "Free 9")


# ---------------- replay: the path's own IR moves ----------------

def ir_store(back: int):
    """One team, cap 3, one IR slot, full of 1 (40 FP), 2 (20) and 3 (22); 9 (15) is a free agent. 1 is tagged OUT from
    Monday and sits until day `back`, when he is ACTIVE and plays. The manager leaves him on the bench all week."""
    from tests.test_engine_lineup import NOW, day
    con = store.connect(":memory:")
    store.save_scoring(con, {"PTS": 1.0}, NOW, SLOTS)
    for pid in (1, 2, 3, 9):
        con.execute("INSERT INTO players(player_id, name, norm_name, eligible_slots) VALUES (?,?,?,?)",
                    (pid, f"P{pid}", f"p{pid}", json.dumps([0, 4, 11])))
    for i in range(14):
        d, gid, per = day(i), 100 + i, i + 1
        con.execute("INSERT INTO periods VALUES (2027, ?, ?, 1)", (per, d))
        con.execute("INSERT INTO nba_games VALUES (?, 2027, ?, ?, ?, 1, 2, 100, 90, 'STATUS_FINAL', 2)",
                    (gid, d, d + "T19:00:00", per))
        sits = 7 <= i < back
        for pid, fp in {1: 40, 2: 20, 3: 22, 9: 15}.items():
            if not (pid == 1 and sits):
                con.execute("INSERT INTO player_games VALUES (?, ?, 2027, 1, 1, 30.0, 1, ?, NULL, NULL)",
                            (pid, gid, json.dumps({"PTS": fp})))
        for pid, slot in {1: 12, 2: 4, 3: 11}.items():
            con.execute("INSERT INTO fantasy_lineups VALUES (2027, ?, 10, ?, ?, NULL)", (per, pid, slot))
        con.execute("INSERT INTO team_period_points VALUES (2027, ?, 10, ?, 60)", (per, 1 if i < 7 else 2))
        if i >= 7:
            snap = con.execute("INSERT INTO snapshots(kind, season, period, taken_at) VALUES ('pre_lock', 2027, ?, ?)",
                               (per, d + "T17:45:00")).lastrowid
            con.execute("INSERT INTO player_status(snap_id, player_id, injury_status, expected_return) VALUES (?,1,?,?)",
                        (snap, "OUT" if sits else "ACTIVE", day(back) if sits else None))
    return con


def ir_week(back: int):
    from engine.history import History
    from tests.test_engine_lineup import day
    con = ir_store(back)
    (tw,) = mr.replay(con, History.load(con, {"PTS": 1.0}), 2027, [day(7)], [mr.POLICIES["moves"]],
                      table=StreakTable({}, {}, ()), shape={"active_cap": 3, "ir_slots": 1, "playoff_teams": 1})
    return tw


def test_a_player_the_engine_put_on_ir_stays_there_while_he_is_out():
    from tests.test_engine_lineup import day
    tw = ir_week(back=14)
    assert [m[:3] for m in tw.policy_moves["moves"]] == [(day(7), 9, 1)]        # IR 1, add 9: nobody dropped
    assert "moves" not in tw.forced
    assert tw.policy_fp["moves"] == 7 * (20 + 22 + 15)


def test_a_player_the_engine_put_on_ir_comes_back_when_he_is_healthy():
    from tests.test_engine_lineup import day
    tw = ir_week(back=11)
    assert tw.forced["moves"] == [(day(11), 9)]                 # the roster is full again: the cheapest one goes
    assert tw.policy_fp["moves"] == 4 * (20 + 22 + 15) + 3 * (40 + 20 + 22)


def test_a_mirrored_ir_move_needs_an_open_ir_slot_on_the_path():
    path = {1: "IR", 2: "BE", 3: "BE"}                      # 1 was put there by the path's own move
    assert mr._follow_ir(path, {1: "BE", 2: "IR", 3: "BE"}, {1}, ir_slots=1) == set()
    assert path == {1: "IR", 2: "BE", 3: "BE"}              # no room: 2 stays active, as ESPN would have it
    path = {1: "IR", 2: "BE"}
    assert mr._follow_ir(path, {2: "IR", 1: "BE"}, set(), ir_slots=1) == {1}
    assert path == {1: "BE", 2: "IR"}                       # the manager's swap: the slot is freed first


# ---------------- the plan for players still out on IR ----------------

def test_when_cleared_gives_each_player_still_out_on_ir_one_option_with_a_drop_of_his_own():
    # 4 is healthy (his fix is real and comes first: drops 3, the cheapest); 5 is still OUT: once cleared he costs 2.
    b = board([r(1), r(2, fpg=8), r(3, fpg=6), r(4, slot="IR", tag="ACTIVE"), r(5, slot="IR", tag="OUT")], [fa(9, fpg=5)],
              {1: 30, 2: 8, 3: 6, 4: 20, 5: 25, 9: 5}, ir_slots=2)
    res = mv.evaluate(b, 0.25)
    assert [(f.activate.player_id, f.drop.player_id) for f in res.ir_fixes] == [(4, 3)]
    (plan,) = mv.when_cleared(b, 0.25)
    assert (plan.activate.player_id, plan.drop.player_id) == (5, 2)
    assert plan.week_gain > 0 and not plan.activate.out
    assert mv.when_cleared(board([r(1), r(5, slot="IR", tag="OUT", out_for_season=True)], [fa(9)], {1: 30, 5: 0, 9: 5})) == []


def test_evaluate_only_one_free_agent_gives_the_move_he_has_in_the_full_run():
    b = board([r(1), r(2), r(3, fpg=6)], [fa(8, fpg=25), fa(9, fpg=5)], {1: 30, 2: 20, 3: 6, 8: 25, 9: 5})
    full, one = mv.evaluate(b, 0.25), mv.evaluate(b, 0.25, only={9})
    assert [m.add.player_id for m in one.best_by_add] == [9]
    a, b_ = next(m for m in full.best_by_add if m.add.player_id == 9), one.best_by_add[0]
    assert (a.drop.player_id, a.score) == (b_.drop.player_id, b_.score)


def test_when_cleared_counts_the_drops_games_up_to_the_return():
    # 5 is back on the last day: only that day is lost for the drop (6) and won for him (25).
    b = board([r(1), r(2, fpg=8), r(3, fpg=6), r(5, slot="IR", tag="OUT", expected_return=DAYS[2])], [fa(9, fpg=5)],
              {1: 30, 2: 8, 3: 6, 5: 25, 9: 5})
    (plan,) = mv.when_cleared(b, 0.25)
    assert plan.drop.player_id == 3 and plan.week_gain == pytest.approx(25 - 6)
