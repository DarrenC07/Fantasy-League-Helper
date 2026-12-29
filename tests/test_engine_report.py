"""The engine's full run (engine/report.py) and its Discord text (engine/posts.py) on the small fake league."""
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from agents import web_news
from core import league_settings as ls
from core.proposal import Proposal
from engine import live, moves, official, report, store
from engine.availability import StreakTable
from tests import fake_league as fl
from tests.fake_league import CENTER, TARGET, at, day, player

MORNING, PRE_LOCK = at(TARGET, "08:00"), at(TARGET, "18:15")
SWITCHES = dict(engine_posts=True, official_report=True, absence_curve=True, engine_sections=True)


def ours():
    return [player(1, "Star Guard", 1, 40, "PG"), player(2, "Big Center", 1, 30, "C", CENTER),
            player(3, "Third Guard", 3, 20, "UT"), player(4, "Bench Guard", 5, 15), player(5, "Deep Guard", 3, 5)]


@pytest.fixture
def world(monkeypatch):
    """run(roster, free, now, **switches) -> EngineReport. `world.rows` = the official report served, None = the host is down."""
    w = NS(rows=[], con=store.connect(":memory:"))

    @contextmanager
    def opened(path=None):
        yield w.con
    monkeypatch.setattr(store, "opened", opened)
    monkeypatch.setattr(official, "PAUSE_S", 0.0)
    monkeypatch.setattr(official, "parse", lambda pages: pages)

    def fetch(stamp):
        if w.rows is None:
            raise OSError("no route")
        return official.Report(stamp, [official.Row(day(TARGET), t, n, s, "") for t, n, s in w.rows])
    monkeypatch.setattr(official, "fetch", fetch)
    monkeypatch.setattr(web_news, "activate", lambda now: None)         # it reads the web and writes cache/web_news.json
    monkeypatch.setattr(report, "matchup", lambda *a, **k: NS(projection=None))
    monkeypatch.setattr(report, "digest", lambda *a, **k: None)
    monkeypatch.setattr(report, "league_watch", lambda *a, **k: None)
    monkeypatch.setattr(report, "older_sections", lambda *a, **k: None)

    def build(roster=None, free=None, used=0):
        roster = roster or ours()
        free = free if free is not None else [player(21, "Free Guard", 6, 12), player(22, "Free Center", 2, 8, elig=CENTER)]
        theirs = [player(11, "Rival Guard", 2, 25, "PG"), player(12, "Rival Center", 4, 25, "C", CENTER)]
        w.con = store.connect(":memory:")
        fl.fill_store(w.con, [*roster, *theirs, *free])
        w.league = fl.league(roster, theirs, free, used=used)
        monkeypatch.setattr(moves, "fetch_pool", lambda league: fl.pool(free))
        return w

    def run(now=PRE_LOCK, **switches):
        ls.activate(replace(fl.SETTINGS, **{**SWITCHES, **switches}))
        return report.run(w.league, w.league.teams[0], 2027, now)
    w.build, w.run = build, run
    return w


def good_pool():
    """One free agent worth adding, and a second one who sets the replacement level."""
    return [player(21, "Free Guard", 6, 28), player(23, "Spare Guard", 6, 20), player(22, "Free Center", 2, 8, elig=CENTER)]


def kinds(r):
    return [p.kind for p in r.proposals]


def test_the_lineup_reads_the_report_and_the_moves_only_warn_about_it(world):
    world.build(free=good_pool()).rows = [(3, "Third Guard", "OUT"), (6, "Free Guard", "DOUBTFUL")]
    r = world.run()
    lineup = r.proposals[0]
    assert lineup.kind == "lineup" and ["Third Guard", "UT", "BE"] in lineup.move["changes"]
    d = day(TARGET)
    assert r.lineup.outlooks[3].p == 0.0 and r.moves.board.outlooks[d][3].p > 0.5       # the moves don't see it ...
    add = next(p for p in r.proposals if p.move.get("add") == "Free Guard")
    (line,) = [c for c in add.checks if "official injury report" in c and "Free Guard" in c]
    assert "DOUBTFUL" in line and "doesn't count" in line
    plain = next(p for p in world.run(official_report=False).proposals if p.move.get("add") == "Free Guard")
    assert (plain.id, plain.week_fp, plain.ros_fp) == (add.id, add.week_fp, add.ros_fp)     # ... nor change their value


def test_a_report_the_value_already_counts_is_not_called_uncounted(world):
    roster = [player(1, "Star Guard", 1, 40, "PG"), player(2, "Big Center", 1, 30, "C", CENTER), player(3, "Idle Guard", 3, 24),
              player(6, "Mid Guard", 5, 23, tag="OUT"), player(5, "Back Guard", 3, 28, "IR")]
    world.build(roster).rows = [(5, "Mid Guard", "OUT")]
    fix = next(p for p in world.run().proposals if p.kind == "ir")
    assert fix.move["to_ir"] == "Mid Guard"
    (line,) = [c for c in fix.checks if "official injury report" in c]
    assert "doesn't count" not in line


def test_switches_reach_the_run(world, monkeypatch):
    world.build().rows = [(3, "Third Guard", "OUT")]
    asked = []
    fit = StreakTable.fit.__func__
    monkeypatch.setattr(StreakTable, "fit", classmethod(lambda cls, *a, curve=False, **k: (
        asked.append(curve), fit(cls, *a, curve=curve, **k))[1]))
    r = world.run(official_report=False, absence_curve=False)
    assert asked == [False] and "lineup" not in kinds(r) and r.injuries.report_at is None
    world.run(official_report=True, absence_curve=True)
    assert asked == [False, True]


def test_a_part_the_moves_do_not_need_never_sinks_the_run(world, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    world.build()
    for name in ("matchup", "digest", "league_watch"):
        monkeypatch.setattr(report, name, boom)
    monkeypatch.setattr(report.trading, "plan_live", boom)
    monkeypatch.setattr(report.moves, "when_cleared", boom)
    r = world.run()
    assert r.trades is None and r.week is None and r.ir_plans == [] and r.moves is not None
    assert len(r.notes) == 4 and all("RuntimeError" in n for n in r.notes)


def test_a_failed_source_is_in_the_notes(world):
    world.build().rows = None
    r = world.run()
    assert any("official injury report" in n for n in r.notes)


def test_trades_are_kept_as_proposals_after_the_moves(world, monkeypatch):
    world.build().rows = []
    trade = Proposal("trade", {"give": ["A"], "get": ["B"], "give_ids": [1], "get_ids": [3]}, "TRADE", "why", 1.0, 2.0, "A", None)
    monkeypatch.setattr(report.trading, "plan_live", lambda *a, **k: NS(proposals=lambda: [trade], notes=[]))
    r = world.run()
    assert kinds(r)[-1] == "trade" and trade not in r.actions


def test_the_lineup_says_when_a_move_drops_a_player_it_starts(world):
    # Third is ruled out tonight, so the lineup starts Bench; Free is worth more than Bench, the cheapest drop.
    roster = [player(1, "Star Guard", 1, 40, "PG"), player(2, "Big Center", 1, 30, "C", CENTER),
              player(3, "Third Guard", 3, 20, "UT"), player(4, "Bench Guard", 5, 10), player(5, "Deep Guard", 3, 19)]
    world.build(roster, good_pool())
    world.rows = [(3, "Third Guard", "OUT"), (3, "Deep Guard", "OUT")]
    r = world.run()
    lineup, add = r.proposals[0], next(p for p in r.proposals if p.kind == "add_drop")
    assert ["Bench Guard", "BE", "UT"] in lineup.move["changes"] and add.move["drop"] == "Bench Guard"
    assert any(add.id in c and "Bench Guard" in c for c in lineup.checks)


def test_moves_carry_the_latest_news_on_their_players(world):
    world.build(free=good_pool())
    fl.headline(world.con, 21, at(TARGET, "12:00"), "Guard joins the starting five")
    world.con.commit()
    add = next(p for p in world.run().proposals if p.move.get("add") == "Free Guard")
    assert any(c.startswith("[News] Free Guard: 2026-11-16 Guard joins the starting five") for c in add.checks)


def test_the_league_section_values_trades_with_the_engine(world, monkeypatch):
    from agents.league_watcher import Trade
    got = []
    monkeypatch.setattr(report, "league_watch", lambda *a, assess=None, **k: got.append(assess))
    world.build()
    world.run()
    sides = got[0](Trade(MORNING, [("Team A", "Team B", "Rival Guard"), ("Team B", "Team A", "Star Guard")]))
    assert sides["Team B"].vor_gets > 0


# ---------------- moves that only show in the next day's roster ----------------

LATE = at(TARGET + 1, "01:30")          # stats are final, ESPN's own day is still TARGET


def after_a_late_move(world):
    """Tonight we dropped Deep for Free: ESPN shows it from tomorrow's roster on."""
    free = good_pool()
    world.build(free=free)
    mine = world.league.teams[0].roster
    world.league.espn_request.rosters = {TARGET + 1: {10: [*mine[:4], free[0]]}}
    return mine


def names(r):
    return {a.name for a in r.moves.board.roster}


def test_after_the_last_tip_the_run_reads_tomorrows_roster(world):
    mine = after_a_late_move(world)
    r = world.run(LATE)
    assert r.win.target_period == TARGET + 1 and r.notes == []
    assert "Free Guard" in names(r) and "Deep Guard" not in names(r)
    assert {c.name for c in r.lineup.cands} == names(r)
    assert not any("Deep Guard" in str(p.move) for p in r.proposals)
    assert world.league.teams[0].roster is mine and len(mine) == 5          # the league object is left alone


def test_while_games_are_on_the_lineup_is_todays_and_the_moves_know_tomorrows_roster(world):
    after_a_late_move(world)
    r = world.run(at(TARGET, "19:30"))
    assert r.win.phase == "games_live"
    assert "Deep Guard" in {c.name for c in r.lineup.cands} and "Deep Guard" not in names(r)


def test_before_the_first_tip_todays_roster_is_the_one(world):
    after_a_late_move(world)
    world.league.espn_request.down.add("rosters")                           # not even asked
    r = world.run(PRE_LOCK)
    assert "Deep Guard" in names(r) and r.notes == []


def test_tomorrows_roster_that_cannot_be_read_is_named(world):
    after_a_late_move(world)
    world.league.espn_request.down.add("rosters")
    r = world.run(LATE)
    assert "Deep Guard" in names(r) and any("roster" in n and "ConnectionError" in n for n in r.notes)


def test_a_claim_that_clears_after_his_game_does_not_hold_the_lineup_up(world, monkeypatch):
    def warned(clears):
        world.build(free=good_pool()).rows = [(3, "Third Guard", "OUT")]
        monkeypatch.setattr(moves, "fetch_pool", lambda lg: fl.pool(good_pool(), {21: clears} if clears else {}))
        r = world.run()
        lineup, add = r.proposals[0], next(p for p in r.proposals if p.move.get("add") == "Free Guard")
        lineup.checks, lineup.move["changes"] = [], [[add.move["drop"], "BE", "UT"]]
        report.add_checks(r)
        return any("is also the drop in" in c for c in lineup.checks)
    assert warned(None)                                         # a free agent: the drop happens at once
    assert not warned(at(TARGET + 1, "03:00"))                  # he plays tonight, the claim clears after it


# ---------------- rosters lock at the day's first tip, lineups at each player's own ----------------

def test_once_a_game_has_tipped_roster_moves_are_for_the_next_game_day_and_the_lineup_is_still_tonights(world):
    world.build(free=good_pool()).rows = [(3, "Third Guard", "OUT")]
    r = world.run(at(TARGET, "19:30"))
    lineup, add = r.proposals[0], next(p for p in r.proposals if p.move.get("add") == "Free Guard")
    assert (lineup.move["period"], lineup.closes_at) == (TARGET, at(TARGET, "21:00"))          # Third Guard's own tip
    assert (add.move["period"], add.closes_at) == (TARGET + 1, at(TARGET + 1, "19:00"))
    assert r.rosters_locked and r.moves.days[0] == day(TARGET + 1)                              # tonight doesn't count for it


def test_before_the_first_tip_every_roster_move_closes_at_it(world):
    from tests.test_engine_posts import ir_roster, star_pool
    world.build(ir_roster(), star_pool())
    r = world.run(PRE_LOCK)
    moves_ = [p for p in r.proposals if p.kind in ("add_drop", "ir")]
    assert {p.kind for p in moves_} == {"add_drop", "ir"} and {p.closes_at for p in moves_} == {at(TARGET, "19:00")}
    assert not r.rosters_locked and r.moves.days[0] == day(TARGET)


def test_with_any_other_roster_lock_moves_still_count_tonight(world):
    world.build(free=good_pool())
    r = world.run(at(TARGET, "19:30"), roster_lock="INDIVIDUAL_GAME")
    add = next(p for p in r.proposals if p.move.get("add") == "Free Guard")
    assert (add.move["period"], add.closes_at) == (TARGET, at(TARGET, "21:00")) and not r.rosters_locked


def test_trades_follow_the_roster_lock(world, monkeypatch):
    world.build()
    seen = []
    monkeypatch.setattr(report.trading, "plan_live", lambda con, lg, me, win, now, **k: seen.append(win.target_period) or None)
    world.run(PRE_LOCK)
    world.run(at(TARGET, "19:30"))
    assert seen == [TARGET, TARGET + 1]


def test_a_drop_made_after_the_first_tip_leaves_tonights_lineup_alone(world):
    def warned(now):
        world.build(free=good_pool()).rows = [(3, "Third Guard", "OUT")]
        r = world.run(now)
        lineup, add = r.proposals[0], next(p for p in r.proposals if p.move.get("add") == "Free Guard")
        lineup.checks, lineup.move["changes"] = [], [[add.move["drop"], "BE", "UT"]]
        report.add_checks(r)
        return any("is also the drop in" in c for c in lineup.checks)
    assert warned(PRE_LOCK) and not warned(at(TARGET, "19:30"))         # he still plays for us tonight


def test_on_a_matchups_last_evening_moves_are_planned_for_the_next_matchup_and_its_budget(world):
    free = good_pool()
    world.build(free=free, used=7)
    sunday = 3 * 7                                                      # matchup 3 = periods 15-21
    world.league = fl.league(ours(), world.league.teams[1].roster, free, period=sunday, used=7)
    before, after = world.run(at(sunday, "18:15")), world.run(at(sunday, "19:30"))
    assert before.moves.days == [day(sunday)] and before.moves.acq == (7, 7)
    assert after.moves.days == [day(p) for p in range(22, 29)] and after.moves.acq == (0, 7)
    assert before.moves.matchup == 3 and after.moves.matchup == 4


def test_a_day_without_games_is_a_normal_run(world):
    """The break in February: ESPN's own day has no games and no row in the store."""
    world.build(free=good_pool())
    fl.no_games(world.con, world.league, TARGET)
    r = world.run()
    assert r.win.target_period == TARGET + 1 and r.moves.day == day(TARGET + 1) and r.notes == []
