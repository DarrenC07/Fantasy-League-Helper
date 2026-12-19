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


def test_ros_game_count_starts_at_return():
    sched = ["2026-12-21", "2026-12-23", "2026-12-26", "2026-12-28"]
    assert mv.ros_game_count(sched, "2026-12-20", None, None) == 4
    assert mv.ros_game_count(sched, "2026-12-20", None, "2026-12-26") == 2
    assert mv.ros_game_count(sched, "2026-12-20", "2026-12-23", None) == 2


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
