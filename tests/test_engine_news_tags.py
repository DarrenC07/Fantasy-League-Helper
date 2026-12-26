"""engine.news_tags: pre-game injury tags read from the stored news headlines (synthetic data, no network)."""
from datetime import datetime

import pytest

from engine import news_tags as nt
from engine import store


@pytest.mark.parametrize("headline, tag", [
    ("Smith (ankle) has been ruled out for Friday's game against the Heat.", "OUT"),
    ("Smith (ankle) is listed as out for Friday's game against the Heat.", "OUT"),
    ("Smith (rest) won't play in Friday's game against the Heat.", "OUT"),
    ("Smith (ankle) has been downgraded to doubtful for Friday's game.", "DOUBTFUL"),
    ("Smith is questionable for Friday's game against the Heat due to an illness.", "QUESTIONABLE"),
    ("Smith (ankle) has been upgraded to probable for Friday's game.", "PROBABLE"),
    ("Smith (ankle) is available for Friday's game against the Heat.", "AVAILABLE"),
    ("Smith (ankle) will play in Friday's game against the Heat.", "AVAILABLE"),
    ("Smith (ankle) is not listed on the injury report for Friday's game.", "AVAILABLE"),
    ("Smith (ankle) isn't listed on the injury report for Friday's game.", "AVAILABLE"),
    ("Smith will start in Friday's game against the Clippers.", "AVAILABLE"),
])
def test_parse_reads_the_tag_and_the_game_day(headline, tag):
    assert nt.parse(headline) == (tag, 4)


@pytest.mark.parametrize("headline", [
    "Smith totaled 14 points (6-15 FG) and four rebounds over 38 minutes during Sunday's 121-116 loss to the Lakers.",
    "Smith (knee) is questionable to return to Friday's game against the Heat.",
    "Smith (knee) has been ruled out for the rest of Friday's game against the Heat.",
    "Smith (knee) will not return to Friday's game against the Heat.",
    "Smith drills a go-ahead 3 for Minnesota",
])
def test_parse_skips_box_scores_and_in_game_injuries(headline):
    assert nt.parse(headline) is None


def test_parse_without_a_weekday_gives_no_game_day():
    assert nt.parse("Smith (calf) will miss at least four weeks, per a reporter.") == ("OUT", None)


def test_game_day_is_the_next_such_weekday_the_same_day_included():
    friday = datetime(2026, 11, 6, 17, 30)
    assert nt.game_day(friday, 4) == "2026-11-06"
    assert nt.game_day(friday, 6) == "2026-11-08"
    assert nt.game_day(friday, 3) == "2026-11-12"


def item(pid, at, headline):
    return pid, datetime.fromisoformat(at), headline


def test_asof_gives_the_latest_tag_published_by_then():
    tags = nt.NewsTags([
        item(1, "2026-11-05T18:00:00", "Smith (ankle) is questionable for Friday's game against the Heat."),
        item(1, "2026-11-06T18:20:00", "Smith (ankle) has been ruled out for Friday's game against the Heat."),
        item(2, "2026-11-06T18:45:00", "Jones (illness) is available for Friday's game against the Heat."),
    ])
    assert tags.asof("2026-11-06", datetime(2026, 11, 6, 12, 0)) == {1: "QUESTIONABLE"}
    assert tags.asof("2026-11-06", datetime(2026, 11, 6, 18, 30)) == {1: "OUT"}
    assert tags.asof("2026-11-06", datetime(2026, 11, 6, 19, 0)) == {1: "OUT", 2: "AVAILABLE"}
    assert tags.asof("2026-11-07", datetime(2026, 11, 7, 12, 0)) == {}      # a tag is about its own game day


def test_load_reads_the_store_and_leaves_out_items_without_a_time():
    con = store.connect(":memory:")
    add = "INSERT INTO news(uid, source, player_id, published, date_only, headline) VALUES (?,?,?,?,?,?)"
    con.execute(add, ("espn:1", "ESPN", 1, "2026-11-06T16:00:00", 0, "Smith (ankle) is out for Friday's game."))
    con.execute(add, ("rotowire:2", "RotoWire", 2, "2026-11-06T00:00:00", 1, "Jones is out for Friday's game."))
    con.execute(add, ("espn:3", "ESPN", None, "2026-11-06T16:00:00", 0, "Brown is out for Friday's game."))
    assert nt.NewsTags.load(con).asof("2026-11-06", datetime(2026, 11, 6, 19, 0)) == {1: "OUT"}


# ---------------- the outlook and the lineup replay with news ----------------

class Recorder:
    """A model that projects a flat 20 FP and remembers which teammates it was told are out."""
    def __init__(self):
        self.team_out, self.source = {}, None

    def predict(self, view, t):
        from engine.backtest import Pred
        self.source = t.team_out_source
        self.team_out[t.player_id] = set(t.team_out)
        return Pred(20.0, 30.0)


def outlook(lines, news, day_i=10, today_i=10):
    from engine import lineup as lu
    from engine.availability import StreakTable
    from tests.test_engine_lineup import day, hist_of
    h, model = hist_of(lines), Recorder()
    looks = lu.day_outlook(h, h.view(day(day_i - 1)), model, StreakTable({(0, 1): 0.9, (1, 1): 0.5}, {}, ()),
                           list(lines), 2027, day(day_i), day_i + 1, news=news, tag_date=day(today_i))
    return looks, model


def test_outlook_takes_p_plays_from_todays_news():
    lines = {1: [20.0] * 11, 2: [20.0] * 11, 3: [20.0] * 9 + [None, 20.0], 4: [20.0] * 11}
    looks, _ = outlook(lines, {1: "OUT", 2: "QUESTIONABLE", 3: "AVAILABLE"})
    assert looks[1].p == 0.0
    assert looks[2].p == nt.NEWS_RATE["QUESTIONABLE"]
    assert looks[3].p == nt.NEWS_RATE["AVAILABLE"]          # back tonight: not the 0.5 of a missed last game
    assert looks[4].p == 0.9                                # nothing reported: the streak table, as before


def test_outlook_tells_the_projection_who_sits_tonight():
    lines = {1: [20.0] * 11, 2: [20.0] * 11, 3: [20.0] * 9 + [None, 20.0]}
    _, model = outlook(lines, None)
    assert model.team_out[1] == {3}                         # without news: whoever missed the last game
    assert model.source == "ongoing_at_cutoff"
    _, model = outlook(lines, {2: "OUT", 3: "AVAILABLE"})
    assert model.team_out[1] == {2}                         # with news: 2 sits tonight, 3 is back
    assert model.source == "news"                           # tonight's list: complete, unlike for the days ahead


def test_news_about_a_day_ahead_is_not_a_full_list():
    _, model = outlook({1: [20.0] * 11, 2: [20.0] * 11}, {2: "OUT"}, today_i=9)
    assert model.team_out[1] == {2} and model.source == "ongoing_at_cutoff"


def news_replay(headlines, late=()):
    """The 2-team league of test_engine_lineup, team 10 only: P1 (40 FP) and P2 (10) play PG, P3 (30) and P7 (20) C,
    everyone fills UT. Tips at 19:00. On day 3 P1 sits. `late` = players whose NBA team plays at 22:00 instead."""
    from engine import replay as rp
    from engine.availability import StreakTable
    from engine.history import History
    from tests.test_engine_lineup import START, day, replay_store
    con = replay_store()
    con.execute("DELETE FROM player_games WHERE player_id = 1 AND game_id = 103")
    if late:
        for i in range(7):
            con.execute("INSERT INTO nba_games VALUES (?, 2027, ?, ?, ?, 3, 4, 100, 90, 'STATUS_FINAL', 2)",
                        (200 + i, day(i), day(i) + "T22:00:00", i + 1))
            for pid in late:
                con.execute("UPDATE player_games SET game_id = ?, pro_team_id = 3 WHERE player_id = ? AND game_id = ?",
                            (200 + i, pid, 100 + i))
    for i, (at, pid, text) in enumerate(headlines):
        con.execute("INSERT INTO news(uid, source, player_id, published, date_only, headline) VALUES (?,?,?,?,0,?)",
                    (f"espn:{i}", "ESPN", pid, f"{day(3)}T{at}:00", text))
    h = History.load(con, {"PTS": 1.0})
    names = ("engine", "engine_news", "engine_news_recheck")
    days = rp.replay(con, h, 2027, [START.isoformat()], [rp.POLICIES[p] for p in names], teams=[10],
                     table=StreakTable({}, {}, ()))
    return next(d for d in days if d.day == day(3))


def test_replay_with_news_benches_a_player_ruled_out_before_the_deadline():
    d = news_replay([("17:00", 1, "One (knee) has been ruled out for Thursday's game against the Heat.")])
    assert 1 in d.policy_set["engine"] and 1 not in d.policy_set["engine_news"]
    assert d.policy_fp["engine_news"] == 60 and d.policy_fp["engine"] == 50      # P2 + P3 + P7 vs P1's empty night


def test_replay_ignores_news_that_came_out_too_late_to_act_on():
    d = news_replay([("18:50", 1, "One (knee) has been ruled out for Thursday's game against the Heat.")])
    assert 1 in d.policy_set["engine_news"]                 # tip at 19:00: decided 45 minutes before


RULED_OUT = "One (knee) has been ruled out for Thursday's game against the Heat."


def test_recheck_before_a_later_tip_uses_news_from_after_the_first_one():
    d = news_replay([("20:00", 1, RULED_OUT)], late=(1, 2))
    assert 1 in d.policy_set["engine_news"]                 # decided once, before the 19:00 tip
    assert d.policy_set["engine_news_recheck"] == {2, 3, 7} and d.policy_fp["engine_news_recheck"] == 60


def test_recheck_cannot_start_a_player_whose_game_has_tipped():
    d = news_replay([("20:00", 1, RULED_OUT)], late=(1,))
    assert 2 not in d.policy_set["engine_news_recheck"]     # P2 sat on the bench when his 19:00 game began
    assert d.policy_fp["engine_news_recheck"] == 50


# ---------------- absences with a timeline, and the days after tonight ----------------

NOON = datetime(2026, 11, 6, 12, 0)           # a Friday


@pytest.mark.parametrize("headline, until", [
    ("Smith (calf) will miss at least four weeks, per a reporter.", "2026-12-04"),
    ("Smith is expected to be sidelined for the next four-to-six weeks due to a sprain.", "2026-12-18"),
    ("Smith (knee) will be re-evaluated in two weeks.", "2026-11-20"),
    ("Smith (ankle) will be re-evaluated in 10-to-14 days, a reporter says.", "2026-11-20"),
    ("Smith is expected to miss up to two months.", "2027-01-05"),
    ("Smith is expected to miss multiple weeks due to swelling in his left knee.", "2026-11-27"),
])
def test_absence_reads_the_far_end_of_the_timeline(headline, until):
    assert nt.absence_until(headline, NOON) == until


@pytest.mark.parametrize("headline", [
    "Smith (calf) is out for Friday's game against the Heat.",
    "Smith is without a timetable for a return.",
    "Smith totaled 14 points (6-15 FG) in 30 minutes, his best line in two weeks out of the starting five.",
    "Smith has averaged 20 points over the last two weeks.",
])
def test_absence_needs_a_stated_length(headline):
    assert nt.absence_until(headline, NOON) is None


def test_day_tags_carry_a_timeline_to_every_day_before_its_end():
    tags = nt.NewsTags([item(1, "2026-11-06T10:00:00", "Smith (knee) will be re-evaluated in one week.")])
    assert tags.day_tags("2026-11-06", NOON) == {1: "OUT"}
    assert tags.day_tags("2026-11-12", NOON) == {1: "OUT"}
    assert tags.day_tags("2026-11-13", NOON) == {}              # past the date nothing is known: the streak table
    assert tags.returns(NOON) == {1: "2026-11-13"}
    assert tags.returns(datetime(2026, 11, 13, 12, 0)) == {}
    assert tags.day_tags("2026-11-06", datetime(2026, 11, 6, 9, 0)) == {}       # not published yet


def test_a_later_report_on_a_game_ends_the_timeline():
    tags = nt.NewsTags([item(1, "2026-11-06T10:00:00", "Smith (knee) will miss at least two weeks."),
                        item(1, "2026-11-11T10:00:00", "Smith (knee) is questionable for Wednesday's game.")])
    later = datetime(2026, 11, 11, 12, 0)
    assert tags.day_tags("2026-11-11", later) == {1: "QUESTIONABLE"}
    assert tags.returns(later) == {} and tags.day_tags("2026-11-13", later) == {}
    still = nt.NewsTags([item(1, "2026-11-06T10:00:00", "Smith (knee) will miss at least two weeks."),
                         item(1, "2026-11-11T10:00:00", "Smith (knee) is out for Wednesday's game.")])
    assert still.returns(later) == {1: "2026-11-20"} and still.day_tags("2026-11-13", later) == {1: "OUT"}


def test_day_tags_after_tonights_game():
    tags = nt.NewsTags([item(1, "2026-11-06T10:00:00", "Smith (ankle) is out for Friday's game."),
                        item(2, "2026-11-06T10:00:00", "Jones (illness) will play in Friday's game."),
                        item(3, "2026-11-06T10:00:00", "Brown (toe) is questionable for Friday's game.")])
    assert tags.day_tags("2026-11-08", NOON) == {1: "MISSING", 2: "BACK"}
    assert tags.day_tags("2026-11-08", datetime(2026, 11, 7, 12, 0)) == {}      # Friday is in the box scores by now


def test_outlook_for_the_days_after_tonight():
    lines = {1: [20.0] * 11, 2: [20.0] * 9 + [None, 20.0], 3: [20.0] * 11}
    looks, model = outlook(lines, {1: "MISSING", 2: "BACK"})
    assert looks[1].p == 0.5                    # tonight will be his first missed game: the streak table one further on
    assert looks[2].p == 0.9                    # he is back tonight: a player who played his last game
    assert model.team_out[3] == {1}


# ---------------- add/drop on news ----------------

def test_board_reads_each_days_own_news():
    from engine import moves as mv
    from engine.availability import StreakTable
    from tests.test_engine_lineup import SLOTS, day, hist_of
    h = hist_of({1: [20.0] * 12, 2: [30.0] * 12})
    a = [mv.Asset(p, str(p), frozenset(SLOTS), fpg=20.0, gp=10) for p in (1, 2)]
    b = mv.fill_board(h, h.view(day(9)), Recorder(), StreakTable({(0, 1): 0.9, (1, 1): 0.5}, {}, ()), 2027, day(10),
                      [day(10), day(11)], SLOTS, a, [], 3, 1, news={day(10): {1: "OUT"}, day(11): {1: "MISSING"}})
    assert [b.outlooks[d][1].p for d in b.days] == [0.0, 0.5]
    assert [b.outlooks[d][2].p for d in b.days] == [0.9, 0.9]


def test_out_tonight_does_not_empty_the_rest_of_his_season():
    from engine import moves as mv
    from engine.availability import StreakTable
    from tests.test_engine_moves import look
    table = StreakTable({(0, 0): 0.8, (0, 1): 0.9}, {}, ())
    fringe = mv.Asset(1, "P1", frozenset({"PG"}), fpg=12.0, gp=10)
    assert mv.per_game_value(look(1, 12.0, 0.0, source="news:OUT"), table, fringe) == pytest.approx(0.8 * 12.0)


def test_move_replay_on_news_puts_an_injured_player_on_ir_without_a_recorded_tag():
    from engine import move_replay as mr
    from engine.availability import StreakTable
    from engine.history import History
    from tests.test_engine_lineup import day
    from tests.test_engine_moves import ir_store
    con = ir_store(back=11)
    con.execute("DELETE FROM snapshots")
    con.execute("DELETE FROM player_status")
    add = "INSERT INTO news(uid, source, player_id, published, date_only, headline) VALUES (?, 'ESPN', 1, ?, 0, ?)"
    con.execute(add, ("espn:1", day(7) + "T10:00:00", "One (knee) will miss at least 10 days."))
    con.execute(add, ("espn:2", day(11) + "T10:00:00", "One (knee) is available for Friday's game against the Heat."))
    (tw,) = mr.replay(con, History.load(con, {"PTS": 1.0}), 2027, [day(7)],
                      [mr.POLICIES["moves"], mr.POLICIES["moves_news"]], table=StreakTable({}, {}, ()),
                      shape={"active_cap": 3, "ir_slots": 1, "playoff_teams": 1})
    assert tw.policy_moves["moves"] == []                                       # no tag: he is protected and stuck
    assert [m[:3] for m in tw.policy_moves["moves_news"]] == [(day(7), 9, 1)]
    assert tw.forced == {"moves_news": [(day(11), 9)]}
    assert tw.policy_fp["moves_news"] == 4 * (20 + 22 + 15) + 3 * (40 + 20 + 22)
