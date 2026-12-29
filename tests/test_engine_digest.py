"""The news digest on the engine's store (engine/digest.py): what an item says, what is new, and nothing told twice."""
import json
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

from agents import news_digest as older
from engine import digest, store
from engine.digest import about_him, read
from tests import fake_league as fl
from tests.fake_league import CENTER, TARGET, at, day, player

NOW, TODAY = at(TARGET, "17:00"), day(TARGET)           # a Monday


# ---------------- what an item says ----------------

@pytest.mark.parametrize("text", [
    "Thompson racked up 12 points (5-12 FG), eight rebounds and seven assists in 30 minutes with Cade Cunningham (knee) sidelined.",
    "Miller (hip) is probable for Monday's game against the Trail Blazers.",
    "Barnes has averaged 21 points over his last five outings."])
def test_a_recap_a_likely_starter_and_plain_talk_are_no_news(text):
    assert read(text, NOW) is None


@pytest.mark.parametrize("text, label, day_", [
    ("Carter (ankle) has been ruled out for Monday's game against the Kings.", "OUT", TODAY),
    ("Haliburton (left hamstring strain) is questionable for Tuesday's game.", "QUESTIONABLE", day(TARGET + 1)),
    ("Queta (rest) isn't listed on the injury report for Wednesday's game.", "AVAILABLE", day(TARGET + 2)),
    ("Wiggins (Achilles) will be re-evaluated in two weeks.", "OUT until about Nov 30", None),
    ("Mitchell suffered a torn ACL and will miss the remainder of the season.", "OUT for the season", None),
    ("Brooks remains week-to-week in his recovery from a left knee strain.", "injury", None),
    ("Brown (hamstring) is targeting Thursday's game against Dallas for his return.", "return", None),
    ("Collins (ankle) won't return to Saturday's game versus the Bulls.", "left the game", None),
    ("Miller exited Friday's 121-109 win at halftime, ending the game with seven points (2-9 FG).", "left the game", None),
    ("White (shoulder) returned to Wednesday's game against the Magic.", "back in the game", None),
    ("Jackson will start Sunday's game against the Cavaliers.", "role", None),
    ("Jones was traded to the Nuggets on Wednesday as part of a multi-player deal.", "trade", None)])
def test_what_an_item_says(text, label, day_):
    r = read(text, NOW)
    assert (r.label, r.day) == (label, day_)


def test_rotowires_teaser_is_read_with_its_first_sentence():
    text = about_him("RotoWire", "Not playing Monday", "Derrick Jones Jr. (knee) has been ruled out for Monday's game. Kris Murray will start.")
    assert read(text, NOW).label == "OUT" and "will start" not in text
    assert about_him("ESPN", "Head", "Smith has been ruled out for Monday's game.") == "Head"


# ---------------- what is new ----------------

@pytest.fixture
def desk(tmp_path):
    """`item(pid, when, headline)` stores one, `run(channel, now)` -> the digest."""
    ours = [player(1, "Star Guard", 1, 40, "PG"), player(2, "Big Center", 1, 30, "C", CENTER)]
    theirs, free = [player(11, "Rival Guard", 2, 25, "PG")], [player(21, "Free Guard", 6, 12)]
    d = NS(con=store.connect(":memory:"), cache=tmp_path, n=0, ours=ours, theirs=theirs)
    fl.fill_store(d.con, [*ours, *theirs, *free])
    d.league = fl.league(ours, theirs, free)

    def item(pid, when, headline, source="ESPN", summary="", seen=None, date_only=0):
        d.n += 1
        d.con.execute("INSERT INTO news VALUES (?, ?, ?, '', ?, ?, ?, ?, ?, NULL)", (
            f"{source}:{d.n}", source, pid, when.isoformat(), date_only, headline, summary, (seen or when).isoformat()))

    def run(channel="report", now=NOW, day_=TODAY, told=()):
        me, opp = d.league.teams
        return digest.run(d.con, d.league, me, opp, [(21, "Free Guard")], now, channel, day_, tmp_path, free=free, told=told)
    d.item, d.run = item, run
    return d


def lines(d):
    return [(e.player.name, e.item.label) for e in d.entries]


OUT, MAYBE = "Guard (ankle) has been ruled out for Monday's game.", "Guard (ankle) is questionable for Monday's game."


def test_only_what_came_in_since_the_last_run(desk):
    desk.item(1, NOW - timedelta(hours=30), OUT)
    desk.item(1, NOW - timedelta(hours=3), MAYBE)
    assert lines(desk.run()) == [("Star Guard", "QUESTIONABLE")]
    assert lines(desk.run(now=NOW + timedelta(minutes=5))) == []
    desk.item(1, NOW + timedelta(minutes=6), OUT, seen=NOW + timedelta(minutes=9))
    assert lines(desk.run(now=NOW + timedelta(minutes=10))) == [("Star Guard", "OUT")]


def test_the_alerts_first_run_is_silent(desk):
    desk.item(1, NOW - timedelta(hours=1), OUT)
    assert desk.run("alerts").seeded and lines(desk.run("alerts", NOW + timedelta(minutes=5))) == []


def test_the_latest_status_for_a_game_counts(desk):
    desk.item(1, NOW - timedelta(hours=3), MAYBE)
    desk.item(1, NOW - timedelta(hours=1), OUT)
    d = desk.run()
    assert lines(d) == [("Star Guard", "OUT")] and d.quiet == {"ours": 1}


def test_a_status_for_a_game_that_is_over_is_routine(desk):
    desk.item(11, NOW - timedelta(hours=1), OUT)
    d = desk.run(now=at(TARGET + 1, "08:00"), day_=day(TARGET + 1))
    assert lines(d) == [] and d.quiet == {"opp": 1}


def test_one_story_from_two_sources_is_one_line(desk):
    desk.item(1, NOW - timedelta(hours=2), "Star Guard (ankle) is out for Monday’s game.", source="NBC")
    desk.item(1, NOW - timedelta(hours=1), OUT)
    (e,) = desk.run().entries
    assert e.line().startswith("[OUT] **Star Guard**: Star Guard (ankle) is out") and "(NBC+ESPN, " in e.line()


def test_the_same_status_for_the_same_game_is_not_news_again(desk):
    desk.run("alerts", NOW - timedelta(hours=1))
    desk.item(1, NOW - timedelta(minutes=30), OUT)
    assert lines(desk.run("alerts", NOW)) == [("Star Guard", "OUT")]
    desk.item(1, NOW + timedelta(minutes=30), "The team announced he won't play on Monday against anybody at all.", source="NBC")
    assert lines(desk.run("alerts", NOW + timedelta(minutes=31))) == []
    desk.item(1, NOW + timedelta(minutes=32), "Guard (ankle) has been ruled out for Tuesday's game.")
    assert lines(desk.run("alerts", NOW + timedelta(minutes=33))) == [("Star Guard", "OUT")]


# ---------------- nothing told twice ----------------

def test_what_an_alert_posted_is_marked_in_the_report(desk):
    desk.run("alerts", NOW - timedelta(hours=1))
    desk.item(1, NOW - timedelta(minutes=30), OUT)
    desk.run("alerts", NOW)
    desk.item(2, NOW + timedelta(minutes=5), "Center (knee) is questionable for Monday's game.")
    d = desk.run(now=NOW + timedelta(minutes=10))
    assert {e.player.name: e.said for e in d.entries} == {"Star Guard": True, "Big Center": False}


def test_what_a_post_said_is_not_alerted(desk):
    desk.run("alerts", NOW - timedelta(hours=1))
    desk.item(1, NOW - timedelta(minutes=30), OUT)
    digest.remember([(1, "OUT", TODAY)], NOW, desk.cache)
    assert lines(desk.run("alerts", NOW)) == []


def test_what_the_starter_alert_said_is_not_repeated(desk):
    desk.run("alerts", NOW - timedelta(hours=1))
    desk.item(1, NOW - timedelta(minutes=30), OUT)
    desk.ours[0].injuryStatus = "OUT"
    d = desk.run("alerts", NOW, told=[(1, "OUT", TODAY)])
    assert digest.alert_text(d) is None and [c["new"] for c in d.status] == ["OUT"]     # the IR check still sees the change


def test_espns_tag_after_the_news_is_not_a_second_alert(desk):
    desk.run("alerts", NOW - timedelta(hours=1))
    desk.item(11, NOW - timedelta(minutes=30), OUT)
    assert "OPP [OUT] **Rival Guard**" in digest.alert_text(desk.run("alerts", NOW))
    desk.theirs[0].injuryStatus = "OUT"
    assert digest.alert_text(desk.run("alerts", NOW + timedelta(minutes=5))) is None
    desk.theirs[0].injuryStatus = "ACTIVE"
    assert "OUT -> ACTIVE" in digest.alert_text(desk.run("alerts", NOW + timedelta(minutes=10)))


def test_a_tag_nobody_wrote_about_is_alerted(desk):
    desk.run("alerts", NOW - timedelta(hours=1))
    desk.ours[1].injuryStatus = "DAY_TO_DAY"
    assert "OUR Big Center: status ACTIVE -> DAY_TO_DAY" in digest.alert_text(desk.run("alerts", NOW))


# ---------------- taking over from the older digest, and back ----------------

def older_state(desk, **players):
    (desk.cache / older.STATUS_FILE).write_text(json.dumps({"players": {
        str(p.playerId): [p.name, p.injuryStatus, players.get(f"p{p.playerId}")] for p in desk.ours + desk.theirs}}), encoding="utf-8")


def test_return_days_read_another_way_are_no_change(desk):
    older_state(desk, p1=day(TARGET + 1))
    desk.ours[0].injuryStatus = "OUT"
    desk.con.execute("INSERT INTO snapshots VALUES (1, 'pre_lock', 2027, 14, ?, 1, '')", (NOW.isoformat(),))
    desk.con.execute("INSERT INTO player_status(snap_id, player_id, expected_return) VALUES (1, 1, ?)", (day(TARGET + 5),))
    d = desk.run()
    assert [c["kind"] for c in d.status] == ["status"]
    desk.con.execute("UPDATE player_status SET expected_return = ?", (day(TARGET + 9),))
    (c,) = [c for c in desk.run(now=NOW + timedelta(hours=1)).status if c["kind"] == "pushed_back"]
    assert (c["old"], c["new"]) == (day(TARGET + 5), day(TARGET + 9))


def test_the_older_digest_goes_on_from_the_same_state(desk):
    desk.run("alerts", NOW - timedelta(hours=1))
    desk.item(1, NOW - timedelta(minutes=30), OUT)
    desk.run("alerts", NOW)
    digest.remember([(2, "QUESTIONABLE", TODAY)], NOW, desk.cache)
    from agents.news_monitor import NewsItem
    state = json.loads((desk.cache / older.STATE_FILE).read_text(encoding="utf-8"))["alerts"]
    again = NewsItem(NOW - timedelta(minutes=30), OUT, "", seen_at=NOW + timedelta(minutes=2))
    d, _ = older.build_digest("alerts", [older.WatchPlayer(1, "Star Guard", "ours")], {1: [again]}, {}, NOW + timedelta(minutes=5),
                              state, [])
    assert d.entries == []


def test_an_older_report_that_arrives_late_is_no_news(desk):
    desk.run("alerts", NOW - timedelta(hours=1))
    desk.item(1, NOW - timedelta(minutes=30), OUT)
    desk.run("alerts", NOW)
    desk.item(1, NOW - timedelta(minutes=40), "The team lists him as questionable for Monday.", source="NBC", seen=NOW + timedelta(minutes=2))
    assert lines(desk.run("alerts", NOW + timedelta(minutes=5))) == []


def test_a_ruling_that_arrives_after_the_post_is_alerted(desk):
    desk.run("alerts", NOW - timedelta(hours=1))
    digest.remember([(1, "QUESTIONABLE", TODAY)], NOW, desk.cache)
    desk.item(1, NOW - timedelta(minutes=2), OUT, seen=NOW + timedelta(minutes=3))
    assert lines(desk.run("alerts", NOW + timedelta(minutes=5))) == [("Star Guard", "OUT")]
