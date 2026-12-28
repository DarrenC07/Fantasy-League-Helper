"""engine.injury_fit: the scores the adoption rules read (synthetic data, no network)."""
from datetime import datetime

import pytest

from engine import injury_fit as fit
from engine import official as of
from engine import store
from engine.availability import StreakTable
from engine.injuries import InjuryTags
from engine.news_tags import NewsTags
from tests.test_engine_absences import TABLE
from tests.test_engine_lineup import day, hist_of

NEWS = NewsTags([])


def official(clock, status="OUT", pid=2, at_day=10):
    return InjuryTags([], of.OfficialTags([(datetime.fromisoformat(f"{day(at_day)}T{clock}:00"), day(at_day), 1, pid, status)]))


def nights(src, **kw):
    h = hist_of({1: [20.0] * 14, 2: [20.0] * 10 + [None] + [20.0] * 3})            # 2 misses day 10
    return fit.nights(h, TABLE, {"news": NEWS, "official": src}, 2027, day(10), day(10), **kw)


def test_nights_score_every_source_on_the_same_games():
    got = {n.player_id: n for n in nights(official("18:00"))}
    assert set(got) == {1, 2} and got[1].played and not got[2].played
    assert got[2].p == {"news": 0.9, "official": 0.0}
    diff = fit.brier_diff(got.values(), lambda n: n.p["official"], lambda n: n.p["news"])
    assert diff.n == 2 and diff.p < 0


def test_nights_know_only_what_was_out_45_minutes_before_the_tip():
    got = {n.player_id: n for n in nights(official("18:15"))}                       # tip 19:00
    assert got[2].p["official"] == 0.9


def test_nights_stay_within_their_days():
    h = hist_of({1: [20.0] * 14})
    assert {n.date for n in fit.nights(h, TABLE, {"news": NEWS}, 2027, day(5), day(7))} == {day(5), day(6), day(7)}


def recorded(expected, kind="pre_lock", taken="18:00"):
    con = store.connect(":memory:")
    snap = con.execute("INSERT INTO snapshots(kind, season, period, taken_at) VALUES (?, 2027, 11, ?)",
                       (kind, f"{day(10)}T{taken}:00")).lastrowid
    con.execute("INSERT INTO player_status(snap_id, player_id, injury_status, expected_return) VALUES (?, 1, 'OUT', ?)",
                (snap, expected))
    return con


def test_dated_outs_compare_back_on_the_date_with_the_curve():
    h = hist_of({1: [20.0] * 10 + [None] * 4 + [20.0] * 3, 2: [20.0] * 17})
    old, new = TABLE.plain(), TABLE
    got = fit.dated_outs(recorded(day(13)), h, {"old": old, "curve": new}, 2027, day(10), day(15))
    assert [(o.date, o.played) for o in got] == [(day(11), False), (day(12), False), (day(13), False), (day(14), True), (day(15), True)]
    assert [o.p["old"] for o in got] == [0, 0, 0.9, 0.9, 0.9]
    assert [o.p["curve"] for o in got] == [0, 0, 0.2, 0.4, 0.6]                     # 3 missed by the date


@pytest.mark.parametrize("last", [day(9), ""])
def test_dated_outs_read_no_snapshot_after_the_last_day(last):
    h = hist_of({1: [20.0] * 10 + [None] * 4, 2: [20.0] * 14})
    assert fit.dated_outs(recorded(day(13)), h, {"old": StreakTable({}, {}, ())}, 2027, day(5), last) == []


def test_a_morning_after_snapshot_knows_that_nights_games():
    h = hist_of({1: [20.0] * 10 + [None] * 4, 2: [20.0] * 14})
    got = fit.dated_outs(recorded(None, "post_final", "23:45"), h, {"curve": TABLE}, 2027, day(10), day(12))
    assert [(o.date, o.p["curve"]) for o in got] == [(day(11), 0.5), (day(12), 0.7)]    # one missed: tonight's


def test_nights_skip_opening_days_when_nobody_has_enough_games():
    h = hist_of({1: [20.0] * 14})
    assert {n.date for n in fit.nights(h, TABLE, {"news": NEWS}, 2027, day(0), day(4))} == {day(3), day(4)}


def test_a_snapshot_before_the_games_does_not_know_that_nights_result():
    h = hist_of({1: [20.0] * 7 + [None] * 3 + [20.0] * 4, 2: [20.0] * 14})          # OUT before day 10, then he plays it
    (o,) = fit.dated_outs(recorded(None), h, {"curve": TABLE}, 2027, day(10), day(11))
    assert o.p["curve"] == 0.2 and o.played                 # still three games and tonight's missed, as it looked then
