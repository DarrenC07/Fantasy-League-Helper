"""The engine's live plans and the injury inputs they read (engine/live.py), on a small fake league (no network)."""
from datetime import timedelta

import pytest

from core.timing import decision_window
from engine import lineup as lu
from engine import live, moves, official, store
from engine.injuries import DayTags, InjuryTags
from engine.news_tags import NewsTags
from tests import fake_league as fl
from tests.fake_league import CENTER, TARGET, at, day, player

QUIET = dict(log=lambda *a: None, pause=0.0)

MORNING, PRE_LOCK = at(TARGET, "08:00"), at(TARGET, "18:15")


def setup(ours=None, free=None, period=TARGET, **kw):
    """Star (40) and Center (30) start, Third (20) in UT; Bench (15) and Deep (5) sit. Free agents: 12 and 8 FP."""
    ours = ours or [player(1, "Star Guard", 1, 40, "PG"), player(2, "Big Center", 1, 30, "C", CENTER),
                    player(3, "Third Guard", 3, 20, "UT"), player(4, "Bench Guard", 5, 15), player(5, "Deep Guard", 3, 5)]
    theirs = [player(11, "Rival Guard", 2, 25, "PG"), player(12, "Rival Center", 4, 25, "C", CENTER)]
    free = free if free is not None else [player(21, "Free Guard", 6, 12), player(22, "Free Center", 2, 8, elig=CENTER)]
    con = store.connect(":memory:")
    fl.fill_store(con, [*ours, *theirs, *free])
    lg = fl.league(ours, theirs, free, period, **kw)
    return con, lg, lg.teams[0], fl.pool(free)


# ---------------- the lineup reads the news of the day ----------------

def test_the_live_lineup_benches_a_starter_the_tags_rule_out():
    con, lg, me, _ = setup()
    win = decision_window(lg, PRE_LOCK)
    assert lu.plan_live(con, lg, me, win, PRE_LOCK).proposal() is None          # nothing reported: the lineup stands
    plan = lu.plan_live(con, lg, me, win, PRE_LOCK, news=DayTags({3: "OUT"}))
    assert plan.outlooks[3].p == 0.0
    assert sorted(m[0] for m in plan.moves) == ["Bench Guard", "Third Guard"]


# ---------------- moves read the news for the days ahead ----------------

def test_live_moves_read_the_news_and_its_return_dates():
    con, lg, me, pool = setup()
    fl.headline(con, 21, at(TARGET, "07:00"), "Guard (knee) will miss two weeks")
    win = decision_window(lg, MORNING)
    plain = moves.live_board(con, lg, me.roster, win, pool_raw=pool)
    assert plain.board.outlooks[day(TARGET)][21].p > 0.5
    lb = moves.live_board(con, lg, me.roster, win, pool_raw=pool, headlines=NewsTags.load(con), now=MORNING)
    assert lb.board.outlooks[day(TARGET)][21].p == 0.0                          # out for all the matchup's days
    assert next(a for a in lb.board.pool if a.player_id == 21).expected_return == day(TARGET + 14)


def test_espns_own_tag_decides_ir_eligibility_whatever_the_news_says():
    con, lg, me, pool = setup()
    fl.headline(con, 3, at(TARGET, "07:00"), "Guard (knee) will miss two weeks")
    lb = moves.live_board(con, lg, me.roster, decision_window(lg, MORNING), pool_raw=pool, headlines=NewsTags.load(con),
                          now=MORNING)
    hurt = next(a for a in lb.board.roster if a.player_id == 3)
    assert hurt.tag == "ACTIVE" and not hurt.out            # ESPN hasn't tagged him: he can't go to IR yet


# ---------------- what is fetched before a run ----------------

def report_of(stamp, *rows):
    """What official.fetch returns for `stamp`, as a report already parsed: rows = (team, name, status)."""
    return official.Report(stamp, [official.Row(day(TARGET), t, name, status, "") for t, name, status in rows])


@pytest.fixture
def parsed(monkeypatch):
    monkeypatch.setattr(official, "parse", lambda pages: pages)         # `get` below hands over parsed reports


def gather(con, lg, now, get=lambda stamp: None, report=True, ours=(1, 2, 3, 4, 5)):
    return live.gather(con, lg, now, at(TARGET, "19:00"), ours, report=report, get=get, **QUIET)


def test_news_is_fetched_for_players_with_newer_news_ours_first():
    con, lg, *_ = setup()
    old = at(TARGET, "05:00")
    fl.headline(con, 2, old, "Center (ankle) is questionable for Monday's game")
    lg.espn_request.news = {21: [("2026-11-16T11:00:00Z", "Guard is out for Monday's game")],
                            3: [("2026-11-16T12:00:00Z", "Guard (back) has been ruled out for Monday's game")],
                            2: [("2026-11-16T10:00:00Z", "Center (ankle) is questionable for Monday's game")]}
    inj = gather(con, lg, MORNING, report=False)
    assert lg.espn_request.asked == [3, 21] and inj.problems == []       # player 2 has nothing newer than 05:00
    assert inj.tonight(day(TARGET)) == {2: "QUESTIONABLE", 3: "OUT", 21: "OUT"}


def test_a_failed_news_source_is_named_and_the_stored_news_still_counts():
    con, lg, *_ = setup()
    fl.headline(con, 3, at(TARGET, "05:00"), "Guard (back) has been ruled out for Monday's game")
    lg.espn_request.down = {"pool"}
    inj = gather(con, lg, MORNING, report=False)
    assert inj.tonight(day(TARGET)) == {3: "OUT"}
    assert len(inj.problems) == 1 and inj.problems[0].startswith("ESPN news") and "ConnectionError" in inj.problems[0]
    lg.espn_request.down = {21}
    lg.espn_request.news = {21: [("2026-11-16T11:00:00Z", "x")], 1: [("2026-11-16T11:00:00Z", "y")]}
    assert "1 of 2" in gather(con, lg, MORNING, report=False).problems[0]


def test_the_newest_report_is_read_before_the_run_and_only_with_the_switch(parsed):
    con, lg, *_ = setup()
    asked = []

    def get(stamp):
        asked.append(stamp)
        return report_of(stamp, (3, "Third Guard", "OUT"), (3, "Deep Guard", "QUESTIONABLE"))
    off = gather(con, lg, PRE_LOCK, get, report=False)
    assert asked == [] and off.tonight(day(TARGET)) == {} and off.report_at is None
    inj = gather(con, lg, PRE_LOCK, get)
    assert asked == [at(TARGET, "18:00")] and inj.report_at == at(TARGET, "18:00") and inj.problems == []
    tags = inj.tonight(day(TARGET))
    assert tags == {3: "OUT", 5: "QUESTIONABLE"} and tags.filed == {3}
    assert type(inj.news) is NewsTags and inj.news.day_tags(day(TARGET), PRE_LOCK) == {}      # moves never see it


def test_early_statuses_never_read_not_listed_as_healthy(parsed):
    con, lg, *_ = setup()
    inj = gather(con, lg, MORNING, lambda stamp: report_of(stamp, (3, "Third Guard", "QUESTIONABLE")))
    assert inj.early and inj.tonight(day(TARGET)) == {3: "QUESTIONABLE"} and inj.tonight(day(TARGET)).filed == set()
    assert not gather(con, lg, PRE_LOCK, lambda stamp: report_of(stamp)).early
    late = live.gather(con, lg, at(TARGET, "20:15"), at(TARGET, "19:00"), (1,), report=False, **QUIET)
    assert not late.early                                               # the day's first tip has passed


def test_a_failed_report_is_named_and_an_old_one_says_nothing_about_who_is_not_on_it():
    con, lg, *_ = setup()
    fl.official(con, at(TARGET, "12:00"), [(3, 3, "OUT"), (1, None, "NOT_SUBMITTED")])

    def down(stamp):
        raise OSError("no route")
    inj = gather(con, lg, PRE_LOCK, down)
    assert inj.tonight(day(TARGET)) == {3: "OUT"} and inj.tonight(day(TARGET)).filed == set()
    assert len(inj.problems) == 1 and "official injury report" in inj.problems[0] and "12:00" in inj.problems[0]


def test_status_names_where_it_comes_from():
    con, lg, *_ = setup()
    fl.official(con, at(TARGET, "18:00"), [(3, 3, "DOUBTFUL"), (5, 4, "QUESTIONABLE"), (1, 1, "AVAILABLE")])
    fl.headline(con, 4, at(TARGET, "17:30"), "Guard (wrist) has been ruled out for Monday's game")
    fl.headline(con, 2, at(TARGET, "17:30"), "Center (toe) is probable for Monday's game")
    con.commit()
    inj = live.Injuries(PRE_LOCK, at(TARGET, "19:00"), NewsTags.load(con), InjuryTags.load(con), at(TARGET, "18:00"))
    d = day(TARGET)
    assert [inj.status(p, d) for p in (3, 4, 2, 5)] == [("DOUBTFUL", "official report"), ("OUT", "news"),
                                                        ("PROBABLE", "news"), None]
    assert inj.ruled_out(3, [d]) == (d, "DOUBTFUL") and inj.ruled_out(4, [d]) is None       # the report's own word only
