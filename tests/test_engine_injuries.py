"""engine.injuries: the news headlines and the official report as one source (synthetic data, no network)."""
from datetime import datetime

import pytest

from engine import injuries as inj
from engine import official as of
from engine.availability import StreakTable
from tests.test_engine_lineup import day, hist_of
from tests.test_engine_news_tags import Recorder, item

DAY = "2026-11-06"                                  # a Friday
SIX = datetime(2026, 11, 6, 18, 15)
SAYS = {"OUT": "has been ruled out for", "AVAILABLE": "is available for", "QUESTIONABLE": "is questionable for"}


def both(official=None, news=None, report="17:00", published="16:00", team=2):
    """One player's status in each source, on DAY."""
    rows = [(datetime.fromisoformat(f"{DAY}T{report}:00"), DAY, team, 1, official)] if official else []
    items = [item(1, f"{DAY}T{published}:00", f"Smith (ankle) {SAYS[news]} Friday's game.")] if news else []
    return inj.InjuryTags(items, of.OfficialTags(rows))


@pytest.mark.parametrize("official, news, tag", [
    ("QUESTIONABLE", None, "QUESTIONABLE"), (None, "QUESTIONABLE", "QUESTIONABLE"),
    ("QUESTIONABLE", "AVAILABLE", "AVAILABLE"),     # a final ruling beats an open one, whichever came first
    ("DOUBTFUL", "OUT", "OUT"), ("OUT", "QUESTIONABLE", "OUT"),
    ("PROBABLE", "QUESTIONABLE", "PROBABLE"),       # two open ones: the team's own filing
    ("OUT", "AVAILABLE", "OUT"),                    # two rulings: the later one, here the report
])
def test_the_firmer_source_wins(official, news, tag):
    assert both(official, news).asof(DAY, SIX) == {1: tag}


def test_a_ruling_after_the_report_replaces_the_reports():
    assert both("OUT", "AVAILABLE", published="17:30").asof(DAY, SIX) == {1: "AVAILABLE"}


def test_days_know_which_teams_have_filed():
    tags = both("OUT")
    assert tags.day_tags(DAY, SIX).filed == {2}
    assert tags.day_tags(DAY, datetime(2026, 11, 6, 12, 0)).filed == set()
    ahead = tags.day_tags("2026-11-08", SIX)
    assert ahead == {1: "MISSING"} and ahead.filed == set() and ahead.filed_before == {2}


# ---------------- the outlook ----------------

TABLE = StreakTable({(0, 1): 0.9, (1, 1): 0.5, (0, 0): 0.7, (1, 0): 0.4}, {}, ())


def outlook(tags, day_i=10, fp=20.0):
    """Player 1 played every game, player 2 missed the last one; both on team 1."""
    from engine import lineup as lu
    h, model = hist_of({1: [fp] * 14, 2: [fp] * 9 + [None] + [fp] * 4}), Recorder()
    looks = lu.day_outlook(h, h.view(day(9)), model, TABLE, [1, 2], 2027, day(day_i), day_i + 1, news=tags,
                           tag_date=day(10))
    return looks, model


def test_outlook_uses_the_measured_rate_for_status_and_tier():
    for fp, tier in ((20.0, 1), (10.0, 0)):
        looks, _ = outlook(inj.DayTags({1: "QUESTIONABLE"}, filed={1}), fp=fp)
        assert looks[1].p == inj.play_rate("QUESTIONABLE", tier, 0) and looks[1].avail.source == "report:QUESTIONABLE"


def test_a_player_his_team_did_not_list_has_nothing_reported():
    looks, model = outlook(inj.DayTags({}, filed={1}))
    assert looks[1].p == inj.play_rate("UNLISTED", 1, 0) and looks[2].p == inj.play_rate("UNLISTED", 1, 1)
    assert looks[2].p > 0.5                             # he missed the last game: the report says that is over
    assert model.team_out[1] == set()                   # so he isn't an absent teammate either
    looks, model = outlook(inj.DayTags({}, filed={7}))
    assert looks[2].p == 0.5 and model.team_out[1] == {2}       # another team's list says nothing about him


def test_the_days_after_a_list_he_was_not_on():
    tags = inj.DayTags({}, filed_before={1})
    assert outlook(tags, day_i=11)[0][2].p == 0.9       # back tonight: a player who played his last game
    assert outlook(tags, day_i=11, fp=10.0)[0][2].p == 0.4      # a fringe player: he sits healthy too


def test_rates_fall_back_to_the_old_value_where_nothing_was_measured():
    from engine.news_tags import NEWS_RATE
    assert inj.play_rate("DOUBTFUL", 1, 0) == NEWS_RATE["DOUBTFUL"]


# ---------------- measuring the rates ----------------

def test_observe_pairs_each_players_status_with_what_happened():
    from engine import injury_fit as fit
    # Player 1 plays every day but day 5 (listed OUT) and 6 (QUESTIONABLE); player 2 always plays and is never listed.
    h = hist_of({1: [20.0] * 5 + [None, None, 20.0], 2: [10.0] * 8})
    at = lambda i, tag: (datetime.fromisoformat(f"{day(i)}T18:00:00"), day(i), 1, 1, tag)      # noqa: E731
    tags = inj.InjuryTags([], of.OfficialTags([at(5, "OUT"), at(6, "QUESTIONABLE")]))
    obs = fit.observe(h, tags, 2027, day(6))
    got = {(o.player_id, o.date): (o.status, o.tier, o.streak, o.played) for o in obs}
    assert got[(1, day(5))] == ("OUT", 1, 0, False)
    assert got[(1, day(6))] == ("QUESTIONABLE", 1, 1, False)
    assert got[(2, day(6))] == ("UNLISTED", 0, 0, True)
    assert got[(1, day(4))] == ("NONE", 1, 0, True)             # no list in: nothing to learn about lists
    assert min(o.date for o in obs) == day(3)                   # from the fourth game: the tier needs three
    assert max(o.date for o in obs) == day(6)                   # nothing after `until`


def test_rate_counts_games_and_resamples_players():
    from engine import injury_fit as fit
    obs = [fit.Obs(p, day(i), "OUT", 1, 0, p == 1) for p in (1, 2, 3, 4) for i in range(20)]
    r = fit.rate(obs)
    assert (r.n, r.players, r.p) == (80, 4, 0.25)
    assert r.lo == 0.0 and r.hi >= 0.5                          # four players, not eighty independent games
    assert fit.rate([]).n == 0


def test_brier_difference_is_paired_by_player():
    from engine import injury_fit as fit
    obs = [fit.Obs(p, day(i), "OUT", 1, 0, False) for p in range(5) for i in range(4)]
    d = fit.brier_diff(obs, lambda o: 0.0, lambda o: 0.5)
    assert (d.p, d.lo, d.hi) == (-0.25, -0.25, -0.25)


def test_espn_tags_are_read_on_recorded_days_only():
    from engine import injury_fit as fit
    h = hist_of({1: [20.0] * 5 + [None, 20.0]})
    h.status[(2027, 6)] = {1: "DAY_TO_DAY"}                     # period 6 = day 5
    obs = fit.observe(h, fit.EspnTags(h, 2027), 2027, day(6))
    assert [(o.date, o.status, o.played) for o in obs if o.status != "NONE"] == [(day(5), "DAY_TO_DAY", False)]


def test_a_fringe_player_left_off_the_list_sits_the_more_the_longer_he_has_sat():
    p = [inj.play_rate("UNLISTED", 0, k) for k in (0, 1, 2, 3, 9)]
    assert p[0] > p[1] == p[2] > p[3] == p[4]
    assert inj.play_rate("UNLISTED", 1, 1) == inj.play_rate("UNLISTED", 1, 5)       # 15+: too few to split


def test_long_run_value_keeps_a_scratch_and_forgets_an_injury_tag():
    from engine import moves as mv
    from tests.test_engine_moves import look
    fringe = mv.Asset(1, "P1", frozenset({"PG"}), fpg=12.0, gp=10)
    value = lambda src, p: mv.per_game_value(look(1, 12.0, p, source=src), TABLE, fringe)       # noqa: E731
    assert value("report:OUT", 0.0) == value("report:QUESTIONABLE", 0.37) == pytest.approx(0.7 * 12.0)
    assert value("report:UNLISTED", 0.33) == pytest.approx(0.33 * 12.0)


def test_out_tonight_still_waits_for_the_return_date():
    from engine import lineup as lu
    from tests.test_engine_absences import TABLE as CURVED
    h = hist_of({1: [20.0] * 14})

    def p(i):
        return lu.day_outlook(h, h.view(day(9)), Recorder(), CURVED, [1], 2027, day(i), i + 1, news=inj.DayTags({1: "MISSING"}),
                              returns={1: day(13)}, tag_date=day(10))[1].p
    assert (p(11), p(12), p(13)) == (0.0, 0.0, 0.2)             # three missed by day 13


def test_an_empty_list_is_still_tonights_list():
    _, model = outlook(inj.DayTags({}, filed={1}))
    assert model.source == "news"


# ---------------- the replays ----------------

def listed(con, at_day, clock, pid, status, team=1):
    con.execute("INSERT INTO official_status(report_at, game_date, team_id, player_name, player_id, status) "
                "VALUES (?,?,?,?,?,?)", (f"{at_day}T{clock}:00", at_day, team, f"P{pid}", pid, status))


@pytest.mark.parametrize("clock, starts", [("18:00", False), ("18:15", True)])     # tip 19:00, decided 18:15
def test_lineup_replay_benches_a_player_the_official_report_rules_out(clock, starts):
    from engine import replay as rp
    from engine.history import History
    from tests.test_engine_lineup import START, replay_store
    con = replay_store()
    listed(con, day(3), clock, 1, "OUT")
    days = rp.replay(con, History.load(con, {"PTS": 1.0}), 2027, [START.isoformat()],
                     [rp.POLICIES["engine_news"], rp.POLICIES["engine_official"]], teams=[10], table=StreakTable({}, {}, ()))
    d = next(d for d in days if d.day == day(3))
    assert 1 in d.policy_set["engine_news"] and (1 in d.policy_set["engine_official"]) == starts


def move_week(names, table):
    from engine import move_replay as mr
    from engine.history import History
    from tests.test_engine_moves import ir_store
    con = ir_store(back=14)
    con.execute("DELETE FROM player_status")                    # no recorded tag: only the report knows
    for i in range(7, 14):
        listed(con, day(i), "18:00", 1, "OUT")
    (tw,) = mr.replay(con, History.load(con, {"PTS": 1.0}), 2027, [day(7)], [mr.POLICIES[n] for n in names], table=table,
                      shape={"active_cap": 3, "ir_slots": 1, "playoff_teams": 1})
    return tw


def test_move_replay_sends_a_player_the_report_rules_out_to_ir():
    tw = move_week(["moves_news", "moves_official"], StreakTable({}, {}, ()))
    assert [m[:3] for m in tw.policy_moves["moves_official"]] == [(day(7), 9, 1)]       # IR 1, add 9
    assert tw.policy_moves["moves_news"] != tw.policy_moves["moves_official"]


def test_only_the_curve_policies_read_the_curve(monkeypatch):
    from engine import move_replay as mr
    from tests.test_engine_absences import TABLE as CURVED
    real, seen = mr.fill_board, set()

    def spy(hist, view, model, table, *a, **k):
        seen.add((bool(table.ahead), isinstance(next(iter((k["news"] or {"": None}).values())), inj.DayTags)))
        return real(hist, view, model, table, *a, **k)
    monkeypatch.setattr(mr, "fill_board", spy)
    move_week(["moves", "moves_news", "moves_official", "moves_curve", "moves_official_curve"], CURVED)
    assert seen == {(False, False), (False, True), (True, False), (True, True)}
    with pytest.raises(ValueError):
        move_week(["moves_curve"], StreakTable({}, {}, ()))
