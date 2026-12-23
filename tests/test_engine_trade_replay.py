"""engine.trade_replay on a synthetic two-team store (no network, no real store)."""
import json

import pytest

from engine import store
from engine import trade_replay as tr
from engine.availability import StreakTable
from engine.history import History
from tests.test_engine_lineup import NOW, day

SLOTS = ("PG", "C", "UT")
SHAPE = {"active_cap": 3, "ir_slots": 0, "playoff_teams": 1, "final_period": 42}
TABLE = StreakTable({(0, 1): 0.9, (0, 0): 0.9}, {}, ())
PG, C = [0, 11], [4, 11]


def trade_store(later: dict | None = None, trade_day: int | None = None):
    """42 days, a game every day. Team 10 has three centres, team 20 three guards: a spare for a spare fills a hole on
    each side. `later`: FP per game from day 14 on (what really happened after the trade)."""
    con = store.connect(":memory:")
    store.save_scoring(con, {"PTS": 1.0}, NOW, SLOTS, SHAPE)
    elig = {1: C, 2: C, 3: C, 11: PG, 12: PG, 13: PG, 90: PG, 91: C}
    fp = {1: 32, 2: 26, 3: 25, 11: 33, 12: 25, 13: 24, 90: 12, 91: 12}
    for pid, e in elig.items():
        con.execute("INSERT INTO players(player_id, name, norm_name, eligible_slots) VALUES (?,?,?,?)",
                    (pid, f"P{pid}", f"p{pid}", json.dumps(e)))
    for i in range(42):
        d, gid, per = day(i), 100 + i, i + 1
        con.execute("INSERT INTO periods VALUES (2027, ?, ?, 1)", (per, d))
        con.execute("INSERT INTO nba_games VALUES (?, 2027, ?, ?, ?, 1, 2, 100, 90, 'STATUS_FINAL', 2)",
                    (gid, d, d + "T19:00:00", per))
        now = {**fp, **(later or {})} if i >= 14 else fp
        for pid, v in now.items():
            con.execute("INSERT INTO player_games VALUES (?, ?, 2027, 1, 1, 30.0, 1, ?, NULL, NULL)",
                        (pid, gid, json.dumps({"PTS": v})))
        ours, theirs = [1, 2, 3], [11, 12, 13]
        if trade_day is not None and i >= trade_day:
            ours, theirs = [1, 2, 13], [11, 12, 3]
        for team, pids in ((10, ours), (20, theirs)):
            for pid in pids:
                con.execute("INSERT INTO fantasy_lineups VALUES (2027, ?, ?, ?, 12, NULL)", (per, team, pid))
            con.execute("INSERT INTO team_period_points VALUES (2027, ?, ?, ?, 60)", (per, team, i // 7 + 1))
    if trade_day is not None:
        for k, (pid, a, b) in enumerate(((3, 10, 20), (13, 20, 10))):
            con.execute("INSERT INTO transactions VALUES (?, 't1', 2027, ?, 244, ?, NULL, ?, ?, NULL)",
                        (f"m{k}", day(trade_day) + "T12:00:00", pid, a, b))
    return con, History.load(con, {"PTS": 1.0})


def test_replay_scores_both_sides_of_the_top_suggestion_on_what_happened():
    con, h = trade_store()
    rows = tr.replay(con, h, 2027, [day(14)], limit_day=day(27), table=TABLE, shape=SHAPE, policies=["engine"])
    assert {r.team for r in rows} == {10, 20} and all(r.policy == "engine" and r.days == 14 for r in rows)
    a = next(r for r in rows if r.team == 10)
    # The spare centre (25 or 26, no slot) for a spare guard: the open PG slot now scores every day.
    assert a.give and a.get and a.real_me == pytest.approx(14 * {12: 25, 13: 24}[a.get[0]], rel=0.1)
    assert a.real_them > 0 and a.pred_me == pytest.approx(0.9 * a.real_me, rel=0.1)


def test_replay_never_reads_past_the_limit_or_before_the_decision():
    # From day 14 on the guards collapse: the suggestion doesn't know, the score does; days after the limit are unread.
    con, h = trade_store(later={12: 0, 13: 0})
    (a,) = [r for r in tr.replay(con, h, 2027, [day(14)], limit_day=day(20), table=TABLE, shape=SHAPE,
                                 policies=["engine"]) if r.team == 10]
    assert a.days == 7 and a.pred_me > 100 and a.real_me < 30


def test_no_suggestion_counts_as_no_gain_and_metrics_pair_policies():
    rows = [tr.TradeWeek(2027, "w1", 1, "engine", 2, [1], [2], 70.0, 7.0, 35.0, -7.0, 7, 0.0, 100.0),
            tr.TradeWeek(2027, "w1", 2, "engine", None, [], [], 0.0, 0.0, 0.0, 0.0, 7),
            tr.TradeWeek(2027, "w1", 1, "averages", 2, [1], [3], 70.0, 7.0, 7.0, 0.0, 7, 0.0, 100.0),
            tr.TradeWeek(2027, "w1", 2, "averages", None, [], [], 0.0, 0.0, 0.0, 0.0, 7)]
    m = tr.metrics(rows, base="engine")
    e = m["policies"]["engine"]
    assert m["n_team_weeks"] == 2 and e["n_trades"] == 1
    assert e["real_me"]["v"] == pytest.approx(35 / 2) and e["per_trade_me"]["v"] == pytest.approx(35)   # FP per 7 days
    assert e["kept"] == pytest.approx(0.5)                     # half of what was predicted came true
    assert m["policies"]["averages"]["vs_base"]["v"] == pytest.approx((7 - 35) / 2)


def test_actual_trades_are_judged_on_the_rosters_before_them():
    con, h = trade_store(trade_day=15)
    (t,) = tr.actual_trades(tr.Season(con, h, 2027, TABLE, SHAPE), before=day(20), limit_day=day(27))
    assert {t["a"], t["b"]} == {10, 20} and t["day"] == day(15)
    assert abs(t["gap"]) < 60 and t["fair"] and set(t["index"]) == {10, 20}
    assert tr.actual_trades(tr.Season(con, h, 2027, TABLE, SHAPE), before=day(15), limit_day=day(27)) == []


def test_an_actual_trade_late_in_the_day_uses_that_days_rosters():
    # Player 13 joined team 20 on the trade day itself, and the trade went through that night: the day before he was on
    # no roster, so the day's own lineups are the ones before the trade.
    con, h = trade_store(trade_day=15)
    con.execute("DELETE FROM fantasy_lineups WHERE player_id IN (3, 13) AND period >= 15")
    for team, pid in ((10, 3), (20, 13)):
        con.execute("INSERT INTO fantasy_lineups VALUES (2027, 16, ?, ?, 12, NULL)", (team, pid))
    (t,) = tr.actual_trades(tr.Season(con, h, 2027, TABLE, SHAPE), before=day(20), limit_day=day(27))
    assert (t["a"], t["b"], t["give"], t["get"]) == (10, 20, [3], [13])


def test_several_suggestions_in_a_team_week_average_and_stay_one_cluster():
    two = [tr.TradeWeek(2027, "w1", 1, "engine", 2, [1], [2], 10.0, 0.0, 30.0, 0.0, 7),
           tr.TradeWeek(2027, "w1", 1, "engine", 3, [1], [4], 10.0, 0.0, 10.0, 0.0, 7),
           tr.TradeWeek(2027, "w1", 2, "engine", None, [], [], 0.0, 0.0, 0.0, 0.0, 7)]
    e = tr.metrics(two)["policies"]["engine"]
    assert e["n_trades"] == 2 and e["real_me"]["v"] == pytest.approx(10)    # (20 + 0) / 2 team-weeks
    assert e["per_trade_me"]["v"] == pytest.approx(20) == e["per_trade_me"]["lo"]   # one cluster: no spread to draw on


def test_value_check_compares_long_run_values_with_what_players_scored():
    con, h = trade_store()
    v = tr.value_check(con, h, 2027, [day(14)], limit_day=day(27), table=TABLE, shape=SHAPE)
    assert v["n"] == 8 and set(v["mae"]) == {"projection", "averages"}
    assert v["mae"]["projection"] < 6 and v["pairs"]["projection"] > 90
