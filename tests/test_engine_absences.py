"""How long absences run: engine.availability's curve, and its use for the days ahead (synthetic data)."""
from datetime import date, timedelta

import pytest

from engine import availability as av
from engine import moves as mv
from engine.history import Game, History
from tests.test_engine_lineup import SLOTS, day, hist_of


def d(i):
    return (date(2026, 12, 19) + timedelta(days=i)).isoformat()


# Three games missed -> 0.2 for the next game, 0.4 for the one after, 0.6 from the third on; one missed -> 0.5, 0.7, 0.8.
CURVE = {(3, 1, 1): 0.2, (3, 1, 2): 0.4, (3, 1, 3): 0.6, (1, 1, 1): 0.5, (1, 1, 2): 0.7, (1, 1, 3): 0.8,
         (0, 1, 1): 0.9, (0, 1, 2): 0.9, (0, 1, 3): 0.9}
TABLE = av.StreakTable({(0, 1): 0.9, (1, 1): 0.5, (3, 1): 0.2}, {}, (2026,), CURVE)


# ---------------- measuring it ----------------

def test_curve_counts_who_is_back_some_games_later():
    # Everyone misses days 5-6. Player 1 is back on day 7, player 2 on day 8, player 3 never.
    n = 12
    lines = {1: [30.0] * 5 + [None] * 2 + [30.0] * 5, 2: [30.0] * 5 + [None] * 3 + [30.0] * 4, 3: [30.0] * 5 + [None] * 7}
    assert all(len(v) == n for v in lines.values())
    t = av.StreakTable.fit(hist_of(lines), (2027,), curve=True, min_n=1)
    assert t.back(2, 30.0, 1) == pytest.approx(1 / 3) and t.back(2, 30.0, 2) == pytest.approx(2 / 3)
    assert t.back(1, 30.0, 1) == 0.0


def test_curve_is_measured_only_on_request():
    t = av.StreakTable.fit(hist_of({1: [30.0] * 5 + [None] * 7}), (2027,), min_n=1)
    assert t.rates and not t.ahead                  # the policies and live plans in use don't change by themselves


def test_curve_leaves_out_games_after_a_player_changed_teams():
    h = hist_of({1: [30.0] * 5 + [None] * 6, 2: [30.0] * 11})
    moved = Game(1, 9000, 2027, day(7), day(7) + "T19:00:00", 8, 5, 6, True, 30.0, True, 30.0, {})
    games = [g for gs in h.by_player.values() for g in gs]
    h2 = History(games + [moved], [tg for sched in h.team_sched.values() for tg in sched])
    assert av.StreakTable.fit(h, (2027,), curve=True, min_n=1).ahead_n[(1, 1, 3)] == 1
    assert (1, 1, 3) not in av.StreakTable.fit(h2, (2027,), curve=True, min_n=1).ahead_n        # day 8 isn't his team's absence any more


def test_curve_far_ahead_reads_its_last_point_and_thin_cells_fall_back():
    assert TABLE.back(4, 30.0, 25) == 0.6
    thin = av.StreakTable({(0, 1): 0.9, (3, 1): 0.2}, {}, (2026,), {(0, 1, 1): 0.9})
    assert thin.back(4, 30.0, 2) == 0.2                             # no such cell: the next-game rate


# ---------------- P(plays) for the days ahead ----------------

def test_out_with_a_date_sits_until_it_and_then_comes_back_by_the_curve():
    # OUT on the 19th with 1 game missed before; his team plays on the 19th, 21st, 23rd, 25th; ESPN says the 23rd.
    def p(i, ups):
        return av.p_plays(TABLE, 1, 30.0, "OUT", d(i), d(0), d(4), upcoming=tuple(d(x) for x in ups)).p
    assert p(0, [0]) == 0.0 and p(2, [0, 2]) == 0.0
    assert p(4, [0, 2, 4]) == 0.2                   # by then 3 missed (18th, 19th, 21st): the first game since
    assert p(6, [0, 2, 4, 6]) == 0.4


def test_out_without_a_date_reads_the_curve_from_tomorrow_on():
    p = av.p_plays(TABLE, 0, 30.0, "OUT", d(2), d(0), upcoming=(d(0), d(2)))
    assert p.p == 0.5 and p.verified                # one missed (tonight), the next game: no flat 7 days
    assert av.p_plays(TABLE, 0, 30.0, "OUT", d(2), d(0), upcoming=(d(2),)).p == 0.5      # hurt last night, idle tonight


def test_an_untagged_absence_also_ends_some_day():
    assert av.p_plays(TABLE, 4, 30.0, None, d(0), upcoming=(d(0),)).p == 0.2
    assert av.p_plays(TABLE, 4, 30.0, None, d(4), upcoming=(d(0), d(2), d(4))).p == 0.6
    assert av.p_plays(TABLE, 0, 30.0, None, d(4), upcoming=(d(0), d(2), d(4))).p == 0.9
    assert av.p_plays(TABLE, 4, 30.0, "ACTIVE", d(4), recently_tagged=True, upcoming=(d(0), d(2), d(4))).p == 0.9


def test_without_the_curve_nothing_changes():
    old = av.StreakTable({(0, 1): 0.9, (3, 1): 0.2}, {}, (2026,))
    ups = tuple(d(i) for i in range(6))
    assert av.p_plays(old, 0, 30.0, "OUT", d(5), d(0), d(5), upcoming=ups).p == 0.9
    assert av.p_plays(old, 4, 30.0, None, d(5), upcoming=ups).p == 0.2


def outlook(table, day_i, **kw):
    from engine import lineup as lu
    from tests.test_engine_news_tags import Recorder
    h = hist_of({1: [20.0] * 14, 2: [20.0] * 14})
    return lu.day_outlook(h, h.view(day(9)), Recorder(), table, [1], 2027, day(day_i), day_i + 1, tag_date=day(10), **kw)[1].p


def test_outlook_counts_the_team_games_between_now_and_the_day():
    tags = {"tags": {1: "OUT"}}
    assert outlook(TABLE, 10, **tags) == 0.0
    assert outlook(TABLE, 11, **tags) == 0.5 and outlook(TABLE, 12, **tags) == 0.7
    assert outlook(TABLE, 13, **tags, returns={1: day(13)}) == 0.2       # 3 missed by then


def test_outlook_after_a_game_the_news_says_he_misses():
    assert outlook(TABLE, 11, news={1: "MISSING"}) == 0.5
    assert outlook(TABLE, 12, news={1: "MISSING"}) == 0.7               # two games on: likelier back


# ---------------- the rest of the season ----------------

def board(table, tag="OUT", expected=None):
    from tests.test_engine_news_tags import Recorder
    h = hist_of({1: [20.0] * 40, 2: [20.0] * 40})
    a = [mv.Asset(1, "1", frozenset(SLOTS), tag=tag, expected_return=expected, fpg=20.0, gp=10),
         mv.Asset(2, "2", frozenset(SLOTS), fpg=20.0, gp=10)]
    return mv.fill_board(h, h.view(day(9)), Recorder(), table, 2027, day(10), [day(10), day(11)], SLOTS, a, [], 3, 1,
                         tags={1: tag}, returns={1: expected} if expected else {})


def test_rest_of_season_games_shrink_by_the_games_an_absence_usually_costs_after_the_date():
    assert board(TABLE).ros_games[2] == 28                              # days 12-39
    # Date = day 15: 5 missed by then, then the curve's share of a healthy player's games: 0.2, 0.4, 0.6 ... of 0.9.
    # Lost over days 15-39: 0.78 + 0.56 + 23 x 0.33 = 9 games -> counted from day 24.
    assert board(TABLE, expected=day(15)).ros_games[1] == 16
    old = av.StreakTable({(0, 1): 0.9, (3, 1): 0.2}, {}, (2026,))
    assert board(old, expected=day(15)).ros_games[1] == 25              # every game from the date on


def test_trades_count_the_same_games_as_moves():
    h = hist_of({1: [20.0] * 40, 2: [20.0] * 40})
    a = mv.Asset(1, "1", frozenset(SLOTS), tag="OUT", expected_return=day(15), fpg=20.0, gp=10)
    dates = mv.game_dates(h, h.view(day(9)), 2027, day(10), day(11), [a], {}, None, day(10), TABLE)
    assert len(dates[1]) == 16 and dates[1][0] == day(24)


