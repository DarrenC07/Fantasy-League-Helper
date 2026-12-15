import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.league_watcher import (PlayerValue, Trade, Tx, WeekProjection, group_trades,  # noqa: E402
                                   handoff_flags, parse_topics, standings_table, top_n_counts,
                                   trade_flags, weekly_scores)

T0 = datetime(2026, 12, 8, 12)


def team(name, tid, w=0, l=0, pf=0.0):
    return NS(team_name=name, team_id=tid, wins=w, losses=l, ties=0, points_for=pf)


def test_weekly_scores_only_finished_matchups():
    sched = [{"matchupPeriodId": 1, "home": {"teamId": 1, "totalPoints": 900}, "away": {"teamId": 2, "totalPoints": 800}},
             {"matchupPeriodId": 2, "home": {"teamId": 1, "totalPoints": 50}}]
    assert weekly_scores(sched, before=2) == {1: {1: 900.0, 2: 800.0}}


def test_top5_counts_and_ties_at_cutoff(top5):
    week = {t: 1000 - 10 * t for t in range(1, 11)}   # team 1 best ... team 10 worst
    week[6] = week[5]                                 # tie for 5th: both count
    c = top_n_counts({1: week})
    assert sum(c.values()) == 6 and c[6] == 1 and 7 not in c


def test_standings_by_espn_record_then_points_for(top5):
    # ESPN's wins already include the top-5 point: h2h = wins - top-5 weeks.
    teams = [team("A", 1, 5, 1, 4000), team("B", 2, 4, 2, 4500), team("C", 3, 4, 2, 3000)]
    week = {1: 100, 2: 90, 3: 1, 4: 80, 5: 70, 6: 60, 7: 5, 8: 4, 9: 3, 10: 2}   # top 5: 1, 2, 4, 5, 6
    rows = standings_table(teams, {1: week, 2: week})
    assert [(r.team, r.h2h_wins, r.top5) for r in rows] == [("A", 3, 2), ("B", 2, 2), ("C", 4, 0)]


NAMES = {1: "X", 2: "Y", 3: "Z"}
PLAYERS = {11: "p1", 12: "p2", 13: "p3", 19: "p9"}


def topic(when, *msgs):
    return {"date": when.timestamp() * 1000, "messages": [dict(zip(("messageTypeId", "from", "to", "for", "targetId"), m))
                                                          for m in msgs]}


def test_trade_grouping_from_raw_topics_keeps_receivers():
    txs = parse_topics([topic(T0, (244, 1, 2, None, 11), (244, 2, 1, None, 12), (244, 2, 1, None, 13)),
                        topic(T0 - timedelta(days=1), (178, None, 1, None, 19), (239, None, None, 3, 13))],
                       NAMES, PLAYERS)
    assert [(t.team, t.action, t.player) for t in txs[-2:]] == [("X", "FA ADDED", "p9"), ("Z", "DROPPED", "p3")]
    trades = group_trades(txs)
    assert len(trades) == 1
    assert trades[0].sent == {"X": ["p1"], "Y": ["p2", "p3"]}
    assert trades[0].received("X") == ["p2", "p3"] and trades[0].received("Y") == ["p1"]


def test_one_way_trade_has_both_teams():
    tr = group_trades(parse_topics([topic(T0, (244, 1, 2, None, 11))], NAMES, PLAYERS))[0]
    assert tr.sent == {"X": ["p1"], "Y": []}
    assert tr.describe() == "X sends p1; Y sends nothing"


VALUES = {"star": PlayerValue(2000, 150), "scrub": PlayerValue(400, 120), "mid": PlayerValue(1000, 60),
          "mid2": PlayerValue(950, 70)}


def tr2(x_sends, y_sends, when=T0):
    return Trade(when, [("X", "Y", x_sends), ("Y", "X", y_sends)])


def flags(tr, earlier=(), txs=(), ranks=None, week=None, teams=None, start=datetime.min):
    return trade_flags(tr, VALUES, list(earlier), list(txs), ranks or {}, week, teams or {}, start)


def test_fair_trade_not_flagged():
    assert flags(tr2("mid", "mid2")) == []


def test_value_gap_flagged_with_winner():
    f = flags(tr2("star", "scrub"))
    assert len(f) == 1 and f[0].startswith("value gap: Y gets 1600")


def test_repeat_pair():
    earlier = [Trade(T0 - timedelta(days=20), [("Y", "X", "a"), ("X", "Y", "b")])]
    f = flags(tr2("mid", "mid2"), earlier=earlier)
    assert any(x.startswith("repeat pair") for x in f)


def test_deadline_window():
    from dataclasses import replace

    from core import league_settings as ls
    ls.activate(replace(ls.DEFAULT, trade_deadline=datetime(2027, 2, 22, 12, 0)))
    f = flags(tr2("mid", "mid2", datetime(2027, 2, 15)))
    assert any(x.startswith("deadline: 7 days before the Feb 22 deadline") for x in f)
    ls.activate(replace(ls.DEFAULT, trade_deadline=None))   # a league without a deadline: no flag
    assert not any(x.startswith("deadline") for x in flags(tr2("mid", "mid2", datetime(2027, 2, 15))))


def test_dumping_by_team_out_of_playoffs():
    f = flags(tr2("star", "scrub"), ranks={"X": 10, "Y": 1})
    assert any(x.startswith("dumping: X is #10") for x in f)


def test_flip_after_pickup():
    txs = [Tx(T0 - timedelta(days=1), "X", "FA ADDED", "mid")]
    f = flags(tr2("mid", "mid2"), txs=txs)
    assert any(x.startswith("flip: X picked up mid") for x in f)


def test_close_matchup_win_now_pay_later():
    x, y, z = team("X", 1), team("Y", 2), team("Z", 3)
    wk = WeekProjection(8, [50], {}, [(x, 500, 400), (z, 480, 400), (y, 300, 300)], x, z, pairs=[(x, z), (y, None)])
    # X sends 'mid' (ROS 1000, week 60) for 'scrub' (ROS 400, week 120): +60 this week, -600 ROS.
    f = flags(tr2("mid", "scrub"), week=wk, teams={"X": x, "Y": y})
    close = [s for s in f if s.startswith("close matchup")]
    assert len(close) == 1 and "X vs Z" in close[0] and "+60" in close[0] and "win now, pay later" in close[0]
    # A trade made before this matchup started gets no close-matchup check.
    assert not [s for s in flags(tr2("mid", "scrub"), week=wk, teams={"X": x, "Y": y}, start=T0 + timedelta(hours=1))
                if s.startswith("close matchup")]


def test_loan_between_this_weeks_opponents():
    """A loan: a player lent to this week's opponent in a close matchup, then returned."""
    x, y = team("X", 1), team("Y", 2)
    wk = WeekProjection(8, [50], {}, [(y, 500, 434), (x, 500, 420)], x, y, pairs=[(x, y)])
    out_ = Trade(T0 - timedelta(hours=23), [("Y", "X", "mid")])
    back = Trade(T0, [("X", "Y", "mid")])
    f = flags(back, earlier=[out_], week=wk, teams={"X": x, "Y": y})
    assert any(s.startswith("one-way: Y gets nothing back") for s in f) is False
    assert any(s.startswith("one-way: X gets nothing back") for s in f)
    assert any(s.startswith("round trip: mid went Y -> X") and "23h later" in s for s in f)
    assert any(s.startswith("opponents: X and Y play each other") for s in f)
    assert any(s.startswith("repeat pair") for s in f)


def test_handoff_flags_other_teams_only():
    # Our team (id 7) shows under a new name: matching is by id, so a mid-season rename changes nothing.
    txs = [Tx(T0, "B", "WAIVER ADDED", "p", team_id=2), Tx(T0 - timedelta(hours=20), "A", "DROPPED", "p", team_id=1),
           Tx(T0, "Renamed Us", "FA ADDED", "q", team_id=7), Tx(T0 - timedelta(hours=5), "A", "DROPPED", "q", team_id=1),
           Tx(T0, "C", "FA ADDED", "r", team_id=3), Tx(T0 - timedelta(days=10), "A", "DROPPED", "r", team_id=1)]
    f = handoff_flags(txs, 7)
    assert len(f) == 1 and f[0].startswith("handoff: A dropped p") and "B added him 20h later" in f[0]
    assert handoff_flags(txs, 7, since=T0 + timedelta(hours=1)) == []
    vals = {"p": PlayerValue(500, 50, 31.0)}
    assert "(31.0 FP/G)" in handoff_flags(txs, 7, values=vals)[0]
    assert handoff_flags(txs, 7, values={"p": PlayerValue(300, 30, 18.0)}) == []   # fringe player


def test_cutoff_gap_unchanged_after_move(top5):
    teams = [team(str(i), i) for i in range(10)]
    rows = [(t, 100.0 * (10 - i), 0.0) for i, t in enumerate(teams)]
    wk = WeekProjection(8, [50], {}, rows, teams[2], None)
    assert wk.my_rank == 3 and wk.cutoff_gap == 800 - 500   # vs #6


def test_in_progress_game_keeps_its_unplayed_share():
    from datetime import datetime, timedelta

    from agents.league_watcher import LIVE_GAME, remaining_share
    tip = datetime(2026, 12, 14, 19)
    assert remaining_share(tip, tip - timedelta(minutes=5)) == 0.0        # not started: counted elsewhere
    assert remaining_share(tip, tip) == 1.0
    assert abs(remaining_share(tip, tip + LIVE_GAME / 2) - 0.5) < 1e-9
    assert remaining_share(tip, tip + LIVE_GAME + timedelta(minutes=1)) == 0.0
