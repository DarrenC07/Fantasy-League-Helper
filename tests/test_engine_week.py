"""Every team's projected matchup total on the engine (engine/week.py), on the small fake league."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

from core import league_settings as ls
from core.timing import decision_window
from engine import lineup as lineups
from engine import live, store, week
from tests import fake_league as fl
from tests.fake_league import CENTER, TARGET, at, day, player

MORNING, LAST = at(TARGET, "08:00"), TARGET + 6         # the matchup's last day


def ours():
    return [player(1, "Star Guard", 1, 40, "PG"), player(2, "Big Center", 1, 30, "C", CENTER),
            player(3, "Third Guard", 3, 20, "UT"), player(4, "Bench Guard", 5, 15), player(5, "Deep Guard", 3, 5)]


def rivals():
    return [player(11, "Rival Guard", 2, 25, "PG"), player(12, "Rival Center", 4, 25, "C", CENTER)]


@pytest.fixture
def world():
    w = NS()

    def build(roster=None, period=TARGET, scores=(0.0, 0.0)):
        roster = roster or ours()
        w.con = store.connect(":memory:")
        fl.fill_store(w.con, [*roster, *rivals()])
        w.league = fl.league(roster, rivals(), period=period)
        w.league.box_scores = lambda *a, **k: [NS(home_team=w.league.teams[0], away_team=w.league.teams[1],
                                                  home_score=scores[0], away_score=scores[1])]
        return w

    def run(now=MORNING, report=False):
        ls.activate(replace(fl.SETTINGS, top_n_bonus=1))
        w.win = decision_window(w.league, now)
        w.later = live.rosters(w.league, w.win)[1]
        w.inj = live.stored(w.con, now, w.win.target_slate.first_tip, report)
        w.models, w.day = live.models(w.con, w.win)
        w.race = week.project(w.con, w.league, w.later, w.league.teams[0], w.win, now, w.inj, **w.models)
        return w.race.projection

    def lineup(now):
        return lineups.plan_live(w.con, w.league, w.league.teams[0], w.win, now, news=w.inj.tonight(w.day), **w.models)
    w.build, w.run, w.lineup = build, run, lineup
    return w


def rest(wk, i):
    return next(r for t, _, r in wk.ranked if t.team_id == (10, 20)[i])


def test_the_day_of_the_lineup_is_the_lineup_we_propose(world):
    world.build()
    fl.official(world.con, at(TARGET, "17:30"), [(3, 3, "OUT"), (1, None, ""), (5, None, "")])
    now = at(TARGET, "18:15")
    wk = world.run(now, report=True)
    fp, playing = wk.my_days[TARGET]
    plan = world.lineup(now)
    assert fp == pytest.approx(plan.best.ev) and plan.outlooks[3].p == 0.0 and playing == 4


def test_a_total_is_espns_score_and_the_best_lineup_of_every_day_left(world):
    world.build(scores=(100.0, 90.0))
    wk = world.run()
    me, them = world.league.teams
    assert (wk.matchup, wk.periods, wk.me, wk.opp, wk.pairs) == (3, list(range(TARGET, LAST + 1)), me, them, [(me, them)])
    assert rest(wk, 0) == pytest.approx(sum(fp for fp, _ in wk.my_days.values())) and len(wk.my_days) == 7
    assert 7 * 80 < rest(wk, 0) < 7 * 91 and 7 * 45 < rest(wk, 1) < 7 * 51         # 40 + 30 + 20 a day, 25 + 25 a day
    assert wk.total(me) == pytest.approx(100 + rest(wk, 0)) and wk.my_rank == 1


def test_players_on_ir_do_not_count(world):
    hurt = [player(1, "Star Guard", 1, 40, "IR", tag="OUT"), *ours()[1:]]
    world.build(hurt)
    assert rest(world.run(), 0) < 7 * 66        # 30 + 20 + 15


def test_a_starter_whose_game_is_on_counts_for_the_part_still_to_play(world):
    world.build()
    before, now = world.run(at(TARGET, "18:59")), at(TARGET, "19:00") + timedelta(hours=1)
    wk = world.run(now)
    looks = world.lineup(now).outlooks
    left = 1 - 60 / 135
    # Star and Big play since 19:00; Third (21:00) and Bench (22:30) are still open, the third slot takes the better one
    assert wk.my_days[TARGET][0] == pytest.approx((looks[1].ev + looks[2].ev) * left + looks[3].ev)
    assert wk.my_days[TARGET][1] == 3 and wk.my_days[TARGET + 1] == pytest.approx(before.my_days[TARGET + 1])


def test_after_the_last_tip_tonights_games_still_count_and_later_days_use_the_new_roster(world):
    mine = world.build().league.teams[0].roster
    now = at(TARGET, "22:45")
    before = world.run(now)
    assert world.win.phase == "all_tipped" and before.periods[0] == TARGET + 1 and TARGET not in before.my_days
    third = lineups.plan_live(world.con, world.league, world.league.teams[0], replace(world.win, target_period=TARGET), now,
                              **world.models).outlooks[3].ev
    tonight = rest(before, 0) - sum(fp for fp, _ in before.my_days.values())
    assert tonight == pytest.approx(third * (1 - 105 / 135))        # Star and Big are done, Bench sits
    world.league.espn_request.rosters = {TARGET + 1: {10: mine[1:]}}                # Star Guard was dropped tonight
    after = world.run(now)
    assert after.my_days[TARGET + 1][0] < before.my_days[TARGET + 1][0] - 10
    assert rest(after, 0) - sum(fp for fp, _ in after.my_days.values()) == pytest.approx(tonight)


def test_on_the_matchups_last_evening_only_the_games_still_on_count(world):
    world.build(period=LAST, scores=(500.0, 450.0))
    now = at(LAST, "22:31")
    wk = world.run(now)
    assert wk.matchup == 3 and wk.periods == [] and wk.my_days == {}
    assert 0 < rest(wk, 0) < 20             # Third Guard is halfway; Bench Guard sits
    assert rest(world.run(at(LAST + 1, "01:30")), 0) == 0.0


def test_a_day_reads_what_is_reported_for_it(world):
    world.build()
    fl.headline(world.con, 1, at(TARGET, "07:00"), "Guard (ankle) has been ruled out for Wednesday's game")
    wk = world.run()
    wed = TARGET + 2
    assert day(wed) == "2026-11-18"
    assert wk.my_days[wed][0] < wk.my_days[TARGET][0] - 10


# ---------------- what the league watch reads ----------------

def test_player_values_are_the_engines(world):
    world.build()
    fl.headline(world.con, 1, at(TARGET, "07:00"), "Guard (ankle) has been ruled out for Wednesday's game")
    world.run()
    star, third = (world.race.values()[n] for n in ("Star Guard", "Third Guard"))
    looks = world.race.looks
    assert star.week == pytest.approx(sum(looks[p][1].ev for p in looks)) and star.fpg == pytest.approx(looks[TARGET][1].fp)
    assert star.week < 6.5 * star.fpg and third.week > 6 * third.fpg            # Star sits one of the seven
    assert star.ros == pytest.approx(14 * star.fpg * world.models["table"].rate(0, star.fpg))      # days 15-28


def test_an_injured_player_keeps_his_value(world):
    """The older watch valued him at 0: a star dropped while OUT and picked up by a friend went unflagged."""
    world.build([player(1, "Star Guard", 1, 40, "PG", tag="OUT"), *ours()[1:]])
    world.run()
    assert world.race.values()["Star Guard"].fpg > 30


def test_a_player_on_no_roster_goes_by_his_season(world):
    world.build()
    gone = player(31, "Gone Guard", 6, 18)
    fl.add_player(world.con, gone)
    world.run()
    v = world.race.values({"Gone Guard", "Nobody Known"})
    assert v["Gone Guard"].fpg == pytest.approx(18) and v["Gone Guard"].ros == pytest.approx(14 * 18 * world.models["table"].rate(0, 18))
    assert "Nobody Known" not in v


def test_a_day_without_games_counts_nothing(world):
    world.build()
    fl.no_games(world.con, world.league, TARGET)
    fl.no_games(world.con, world.league, TARGET + 3)
    wk = world.run()
    assert wk.periods == [p for p in range(TARGET, LAST + 1) if p not in (TARGET, TARGET + 3)] == list(wk.my_days)
