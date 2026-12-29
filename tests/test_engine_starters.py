"""A starter ruled out or downgraded before his tip (engine/starters.py): who starts instead, once per change."""
from dataclasses import replace
from datetime import timedelta

import pytest

from agents import live_alerts as la
from agents import orchestrator as orch
from core import league_settings as ls
from engine import official, starters
from tests import fake_league as fl
from tests.fake_league import CENTER, TARGET, at, player
from tests.test_engine_report import PRE_LOCK as NOW
from tests.test_engine_report import ours, world  # noqa: F401 - `world` is a fixture


@pytest.fixture
def check(world, monkeypatch, tmp_path):  # noqa: F811
    """check(now) -> (message, proposals). `check.asked` = the report stamps downloaded, `world.rows` = what they say."""
    world.build()
    ls.activate(replace(ls.current(), engine_posts=True, official_report=True, absence_curve=True))
    asked, served = [], official.fetch
    monkeypatch.setattr(official, "fetch", lambda stamp: asked.append(stamp) or served(stamp))

    def run(now=NOW):
        a = starters.check(world.league, world.league.teams[0], now, tmp_path)
        return (a.text, a.proposals) if a else (None, [])
    run.asked, run.cache = asked, tmp_path
    return run


def test_a_starter_ruled_out_says_who_to_start_with_points_lock_and_id(check, world):  # noqa: F811
    world.rows = [(3, "Third Guard", "OUT")]
    text, (p,) = check()
    first, *rest = text.splitlines()
    assert "Third Guard is OUT (official report)" in first and "Mon 21:00" in first
    o = world.run().lineup.outlooks[4]
    assert f"Start instead: Bench Guard at UT, {o.ev:.1f} expected, locks Mon 22:30" in rest[0]
    assert p.id in rest[1] and "bench Third Guard" in rest[1] and "By Mon 21:00" in rest[1]
    assert p.id == next(x for x in world.run().proposals if x.kind == "lineup").id       # the re-check says the same


def test_once_per_change(check, world):  # noqa: F811
    world.rows = [(3, "Third Guard", "QUESTIONABLE")]
    assert "QUESTIONABLE" in check()[0]
    assert check(NOW + timedelta(minutes=5))[0] is None and check(NOW + timedelta(minutes=16))[0] is None
    world.rows = [(3, "Third Guard", "OUT")]
    assert "was QUESTIONABLE" in check(NOW + timedelta(minutes=32))[0]
    world.rows = [(3, "Third Guard", "AVAILABLE")]
    assert check(NOW + timedelta(minutes=47))[0] is None
    world.rows = [(3, "Third Guard", "DOUBTFUL")]
    assert "DOUBTFUL" in check(NOW + timedelta(minutes=62))[0]


def test_the_news_alone_is_enough(check, world):  # noqa: F811
    ls.activate(replace(ls.current(), official_report=False))
    world.league.espn_request.news = {3: [("2026-11-16T23:05:00Z", "Guard (back) has been ruled out for Monday's game")]}
    text, _ = check()
    assert "Third Guard is OUT (news)" in text and check.asked == []


def test_nobody_else_sets_it_off(check, world):  # noqa: F811
    world.rows = [(5, "Bench Guard", "OUT"), (3, "Third Guard", "PROBABLE"), (2, "Rival Guard", "OUT")]
    assert check()[0] is None                                           # a bench player, a likely starter, the opponent
    world.rows = [(1, "Star Guard", "OUT"), (3, "Third Guard", "PROBABLE")]
    assert check(at(TARGET, "19:20"))[0] is None                        # his game tipped at 19:00


def test_at_most_one_download_per_quarter_hour_and_none_without_a_tip_ahead(check, world):  # noqa: F811
    for m in range(0, 60, 5):
        check(NOW + timedelta(minutes=m))
    assert check.asked == [at(TARGET, "18:00"), at(TARGET, "18:15"), at(TARGET, "18:30"), at(TARGET, "18:45"),
                           at(TARGET, "19:00")][:len(check.asked)] and 4 <= len(check.asked) <= 5
    n = len(check.asked)
    for clock in ("22:31", "23:00", "23:30"):
        assert check(at(TARGET, clock))[0] is None                      # every game of ours has tipped
    assert len(check.asked) == n


def test_a_missing_report_is_not_chased_backwards(check, monkeypatch):
    monkeypatch.setattr(official, "fetch", lambda stamp: check.asked.append(stamp))         # not published
    for m in (0, 5, 10):
        check(NOW + timedelta(minutes=m))
    assert check.asked == [at(TARGET, "18:00")]


def test_what_a_post_already_said_is_not_said_again(check, world):  # noqa: F811
    world.rows = [(3, "Third Guard", "OUT")]
    r = world.run()
    orch.mark_posted(r, NOW, check.cache)
    assert check(NOW + timedelta(minutes=5))[0] is None


def test_espns_own_tag_in_a_post_counts_as_said(check, world):  # noqa: F811
    roster = ours()
    roster[2].injuryStatus = "OUT"
    world.build(roster).rows = []
    orch.mark_posted(world.run(), NOW, check.cache)
    world.rows = [(3, "Third Guard", "OUT")]
    assert check(NOW + timedelta(minutes=20))[0] is None


def test_a_ruling_after_a_post_that_said_questionable_is_told(check, world):  # noqa: F811
    """ESPN's OUT was left from his last game: the post went by the report, so what it said is QUESTIONABLE."""
    world.league.teams[0].roster[2].injuryStatus = "OUT"
    world.rows = [(3, "Third Guard", "QUESTIONABLE")]
    r = world.run()
    assert "Third Guard QUESTIONABLE (official report)" in orch.post_text(r)
    orch.mark_posted(r, NOW, check.cache)
    world.rows = [(3, "Third Guard", "OUT")]
    assert "Third Guard is OUT" in check(NOW + timedelta(minutes=20))[0]


# ---------------- ESPN's own tag ----------------

def tag(world, status, i=2):  # noqa: F811
    world.league.teams[0].roster[i].injuryStatus = status


def minute(m):
    return NOW + timedelta(minutes=m)


def test_espns_tag_getting_worse_sets_it_off_once(check, world):  # noqa: F811
    assert check()[0] is None
    tag(world, "OUT")
    text, (p,) = check(minute(5))
    assert "Third Guard is OUT (ESPN's tag). " in text and "Start instead: Bench Guard" in text and p.kind == "lineup"
    assert check(minute(10))[0] is None
    world.rows = [(3, "Third Guard", "OUT")]
    assert check(minute(30))[0] is None                                 # the report catches up: the same news
    world.rows = []
    tag(world, "ACTIVE")
    assert check(minute(35))[0] is None


def test_a_player_cleared_and_ruled_out_again_is_news_again(check, world):  # noqa: F811
    check()
    for m, status, news in ((5, "OUT", True), (10, "ACTIVE", False), (15, "OUT", True)):
        tag(world, status)
        assert (check(minute(m))[0] is not None) == news


def test_a_tag_seen_for_the_first_time_or_left_from_yesterday_is_no_change(check, world):  # noqa: F811
    tag(world, "OUT")
    assert check()[0] is None and check(minute(5))[0] is None
    st = starters.State.load("2026-11-17", check.cache)                  # the next day starts from the tags last seen
    assert st.tags["3"] == "OUT" and st.known == {} and st.fell == {}


def test_day_to_day_counts_only_when_nothing_is_reported_for_the_game(check, world):  # noqa: F811
    world.rows = [(3, "Third Guard", "PROBABLE")]
    check()
    tag(world, "DAY_TO_DAY")
    tag(world, "DAY_TO_DAY", 1)
    text, _ = check(minute(5))
    assert "Big Center is DAY_TO_DAY (ESPN's tag)" in text and "Third Guard" not in text


def test_a_fresh_out_beats_a_report_that_still_says_questionable(check, world):  # noqa: F811
    world.rows = [(1, "Star Guard", "QUESTIONABLE")]
    assert "Keep him in" in check()[0]
    tag(world, "OUT", 0)
    text, (p,) = check(minute(5))
    assert "Star Guard is OUT (ESPN's tag; the official report still says QUESTIONABLE)" in text
    assert ["Star Guard", "PG", "BE"] in p.move["changes"] and "Keep him in" not in text
    assert check(minute(10))[0] is None
    world.rows = [(1, "Star Guard", "OUT")]
    assert check(minute(30))[0] is None


def test_a_starter_worth_keeping_and_one_nobody_can_replace(check, world):  # noqa: F811
    world.rows = [(1, "Star Guard", "QUESTIONABLE")]
    text, props = check()
    assert "Keep him in" in text and "expected" in text and props == []
    roster = [player(1, "Star Guard", 1, 40, "PG"), player(2, "Big Center", 1, 30, "C", CENTER), player(3, "Third Guard", 3, 20, "UT")]
    world.build(roster)
    ls.activate(replace(ls.current(), engine_posts=True, official_report=True))
    fl.official(world.con, at(TARGET, "18:15"), [(3, 3, "OUT")])
    world.con.commit()
    text, _ = check(NOW + timedelta(minutes=5))
    assert "Nobody on the bench" in text


def test_two_starters_out_and_one_on_the_bench(check, world):  # noqa: F811
    world.build([player(1, "Star Guard", 1, 40, "PG"), player(2, "Big Center", 1, 30, "C", CENTER), player(3, "Third Guard", 3, 20, "UT"),
                 player(4, "Bench Guard", 5, 15)])
    ls.activate(replace(ls.current(), engine_posts=True, official_report=True))
    world.rows = [(1, "Star Guard", "OUT"), (3, "Third Guard", "OUT")]
    text, _ = check()
    assert "Start instead: Bench Guard" in text and text.count("Nobody else on the bench has a game left to replace") == 1


def test_the_alert_still_goes_out_when_the_lineup_fails(check, world, monkeypatch):  # noqa: F811
    world.rows = [(3, "Third Guard", "OUT")]

    def boom(*a, **k):
        raise KeyError("x")
    monkeypatch.setattr(starters.lineups, "plan_live", boom)
    text, props = check()
    assert "Third Guard is OUT" in text and "KeyError" in text and props == []


# ---------------- in the poll ----------------

@pytest.fixture
def poll(check, world, monkeypatch):  # noqa: F811
    from agents import league_watcher as lw
    monkeypatch.setattr(lw, "fetch_transactions", lambda league, size=50, **k: [])
    la.save_seen([], NOW, check.cache)
    return lambda **k: la.poll(world.league, world.league.teams[0], 2027, NOW, check.cache, check.cache / "reports",
                               news=False, **k)


def test_the_poll_posts_it_and_decide_finds_its_id(poll, check, world):  # noqa: F811
    world.rows = [(3, "Third Guard", "OUT")]
    res = poll()
    assert "Third Guard is OUT" in res.messages[0]
    assert orch.find_proposal(res.proposals[0].id, check.cache / "reports").kind == "lineup"


def test_the_poll_goes_on_without_it(poll, world, monkeypatch):  # noqa: F811
    world.rows = [(3, "Third Guard", "OUT")]
    assert poll(time_left=lambda: 60).messages == []                    # not enough of the task's time left
    ls.activate(replace(ls.current(), engine_posts=False))
    assert poll().messages == []
    ls.activate(replace(ls.current(), engine_posts=True))

    def boom(*a, **k):
        raise OSError("x")
    monkeypatch.setattr(starters, "check", boom)
    assert poll().messages == []
