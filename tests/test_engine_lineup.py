"""engine.availability, engine.lineup and engine.replay on synthetic data (no network, no real store)."""
import json
from datetime import date, datetime, timedelta

import pytest

from engine import availability as av
from engine import lineup as lu
from engine import replay as rp
from engine import store
from engine.history import Game, History, TeamGame

START = date(2026, 11, 2)            # a Monday
NOW = datetime(2026, 12, 19, 9, 0)
SLOTS = ("PG", "C", "UT")


def hist_of(lines: dict[int, list], start: date = START, season: int = 2027) -> History:
    """Team 1 hosts team 2 every day. lines[pid][i] = fp for day i, or None (did not play). Minutes 30."""
    games, tgs = [], []
    n = max(len(v) for v in lines.values())
    for i in range(n):
        d = (start + timedelta(days=i)).isoformat()
        gid = 1000 + i
        tgs += [TeamGame(gid, season, d, d + "T19:00:00", i + 1, 1, 2, True, True),
                TeamGame(gid, season, d, d + "T19:00:00", i + 1, 2, 1, False, True)]
        for pid, seq in lines.items():
            fp = seq[i] if i < len(seq) else None
            if fp is not None:
                games.append(Game(pid, gid, season, d, d + "T19:00:00", i + 1, 1, 2, True, 30.0, True, float(fp), {}))
    return History(games, tgs)


def day(i: int) -> str:
    return (START + timedelta(days=i)).isoformat()


# ---------------- availability ----------------

def test_streak_table_measures_play_rates_by_absence():
    # Player 1 plays every game; player 2 plays, then misses 2 and returns; player 3 stops for good after 4 games.
    lines = {1: [30.0] * 12, 2: [30.0] * 4 + [None, None] + [30.0] * 6, 3: [30.0] * 4 + [None] * 8}
    t = av.StreakTable.fit(hist_of(lines), (2027,))
    assert t.rates[(0, 1)] > t.rates[(2, 1)] > t.rates[(1, 1)]
    assert t.rates[(3, 1)] == 0.0 and t.counts[(3, 1)] == 3     # player 3 never came back (3-5 missed)
    assert t.rates[(1, 1)] == 0.0 and t.rates[(2, 1)] == 0.5    # after 1 miss both missed again; after 2, P2 back


def test_absence_streak_counts_team_games_since_his_last():
    h = hist_of({1: [30.0] * 5 + [None, None, None], 2: [20.0] * 8})
    assert av.absence_streak(h.view(day(7)), 1, 2027, 1) == (3, 30.0)
    assert av.absence_streak(h.view(day(7)), 2, 2027, 1)[0] == 0
    assert av.absence_streak(h.view(day(7)), 9, 2027, 1) == (8, 0.0)     # on the team, never played: all missed


def test_p_plays_tags_and_return_dates():
    t = av.StreakTable({(0, 1): 0.9, (3, 1): 0.2}, {}, (2026,))
    out = av.p_plays(t, 0, 30.0, "OUT", "2026-12-19", "2026-12-19", "2026-12-24")
    assert out.p == 0.0 and not out.verified and "until 2026-12-24" in out.source
    assert av.p_plays(t, 0, 30.0, "OUT", "2026-12-23", "2026-12-19", "2026-12-24").p == 0.0
    assert av.p_plays(t, 0, 30.0, "OUT", "2026-12-24", "2026-12-19", "2026-12-24").p == 0.9     # back: streak 0
    assert av.p_plays(t, 0, 30.0, "OUT", "2026-12-25", "2026-12-19").p == 0.0                   # default 7 days
    assert av.p_plays(t, 0, 30.0, "OUT", "2026-12-26", "2026-12-19").p == 0.9
    assert av.p_plays(t, 0, 30.0, "DAY_TO_DAY", "2026-12-19", "2026-12-19").p == av.STATUS_PRIOR["DAY_TO_DAY"]
    assert av.p_plays(t, 0, 30.0, "DAY_TO_DAY", "2026-12-20", "2026-12-19").p == 0.9           # its own day only
    assert av.p_plays(t, 4, 30.0, "ACTIVE").p == 0.2                    # ACTIVE reads the measured table
    assert av.p_plays(t, 4, 30.0, "ACTIVE", recently_tagged=True).p == 0.9      # just cleared: absence over
    assert av.p_plays(t, 4, 30.0).verified and av.p_plays(t, 4, 30.0).p == 0.2


# ---------------- optimizer ----------------

def C(pid, elig, ev, floor=0.0, cur="BE", locked=False, has_game=True):
    return lu.Cand(pid, str(pid), frozenset(elig), ev, floor, cur, locked, has_game)


def test_optimize_respects_eligibility_and_maximizes():
    cands = [C(1, {"PG", "UT"}, 30), C(2, {"PG", "UT"}, 25), C(3, {"C", "UT"}, 10), C(4, {"C", "UT"}, 20)]
    best = lu.optimize(cands, SLOTS)
    assert set(best.starters) == {1, 2, 4} and best.starters[4] == "C" and best.ev == 75
    assert best.bench_with_games == [3]


def test_optimize_keeps_locked_players_and_skips_no_game():
    cands = [C(1, {"PG", "UT"}, 30, cur="BE", locked=True), C(2, {"PG", "UT"}, 5, cur="PG", locked=True),
             C(3, {"C", "UT"}, 0, has_game=False), C(4, {"C", "UT"}, 20)]
    best = lu.optimize(cands, SLOTS)
    assert best.starters.get(2) == "PG" and 1 not in best.starters and 3 not in best.starters


def test_floor_breaks_close_calls_only():
    steady, streaky = C(1, {"UT"}, 20.0, floor=15.0), C(2, {"UT"}, 20.5, floor=5.0)
    assert set(lu.optimize([steady, streaky], ("UT",), floor_w=0.0).starters) == {2}
    assert set(lu.optimize([steady, streaky], ("UT",), floor_w=0.1).starters) == {1}
    far = C(2, {"UT"}, 30.0, floor=5.0)
    assert set(lu.optimize([steady, far], ("UT",), floor_w=0.1).starters) == {2}


def test_day_outlook_uses_only_stats_before_the_day():
    h = hist_of({1: [20.0] * 10 + [90.0], 2: [20.0] * 5 + [None] * 6})
    table = av.StreakTable({(0, 1): 0.9, (3, 1): 0.2}, {}, (2026,))
    from engine.projection import Projection
    looks = lu.day_outlook(h, h.view(day(9)), Projection(), table, [1, 2, 7], 2027, day(10), 11)
    assert looks[1].pred.fp == pytest.approx(20.0, abs=1.0)       # the 90 FP night of day 10 is not seen
    assert looks[1].p == 0.9 and looks[2].p == 0.2                # player 2 missed 5 straight
    assert looks[7].game is None and looks[7].ev == 0.0          # unknown player: no team, no game


def test_stats_cut_off_after_a_day_without_games():
    days = {64: "2026-12-22", 65: "2026-12-23", 67: "2026-12-25", 68: "2026-12-26"}     # no games on Dec 24 (66)
    assert lu.final_day(days, 65, "2026-12-26") == "2026-12-23"
    assert lu.final_day(days, 66, "2026-12-26") == "2026-12-23"         # not the day being decided
    assert lu.final_day({1: "2026-10-20"}, 0, "2026-10-20") == "2026-10-19"


# ---------------- replay ----------------

def replay_store():
    """A 2-team league over 7 days: team 10 starts the wrong player every day; team 20 starts the right ones."""
    con = store.connect(":memory:")
    store.save_scoring(con, {"PTS": 1.0}, NOW, SLOTS)
    elig = {1: [0, 11], 2: [0, 11], 3: [4, 11], 7: [4, 11], 4: [0, 11], 5: [4, 11], 6: [4, 11]}
    for pid, e in elig.items():
        con.execute("INSERT INTO players(player_id, name, norm_name, eligible_slots) VALUES (?,?,?,?)",
                    (pid, f"P{pid}", f"p{pid}", json.dumps(e)))
    pts = {1: 40, 2: 10, 3: 30, 7: 20, 4: 35, 5: 25, 6: 5}
    for i in range(7):
        d, gid, per = day(i), 100 + i, i + 1
        con.execute("INSERT INTO periods VALUES (2027, ?, ?, 1)", (per, d))
        con.execute("INSERT INTO nba_games VALUES (?, 2027, ?, ?, ?, 1, 2, 100, 90, 'STATUS_FINAL', 2)",
                    (gid, d, d + "T19:00:00", per))
        for pid, fp in pts.items():
            con.execute("INSERT INTO player_games VALUES (?, ?, 2027, 1, 2, 30.0, 1, ?, NULL, NULL)",
                        (pid, gid, json.dumps({"PTS": fp})))
        # team 10: players 1, 2, 3, 7; starts 2 (PG) over 1 (bench). team 20: 4, 5, 6; leaves 6 on the bench.
        for team, pid, slot in ((10, 2, 0), (10, 3, 4), (10, 7, 11), (10, 1, 12), (20, 4, 0), (20, 5, 4),
                                (20, 6, 12)):
            con.execute("INSERT INTO fantasy_lineups VALUES (2027, ?, ?, ?, ?, NULL)", (per, team, pid, slot))
        con.execute("INSERT INTO team_period_points VALUES (2027, ?, 10, 1, 60)", (per,))
        con.execute("INSERT INTO team_period_points VALUES (2027, ?, 20, 1, 60)", (per,))
    return con


def test_replay_scores_engine_vs_actual_and_hindsight():
    con = replay_store()
    h = History.load(con, {"PTS": 1.0})
    days = rp.replay(con, h, 2027, [START.isoformat()], [rp.POLICIES["engine"], rp.POLICIES["engine_no_p"]],
                     table=av.StreakTable({}, {}, ()))
    assert len(days) == 14 and all(d.best_fp >= d.actual_fp for d in days)
    assert all(d.recorded_fp == d.actual_fp for d in days)          # replayed actual == ESPN's team points
    t10 = [d for d in days if d.team_id == 10]
    assert all(d.contested for d in t10) and all(d.best_fp == 90 for d in t10)
    assert all(d.policy_fp["engine"] == 90 for d in t10[1:])        # from day 1 on: P1 over P2
    t20 = [d for d in days if d.team_id == 20]
    assert all(d.policy_fp["engine"] == 65 and not d.contested for d in t20)    # fills the slot left open
    assert t10[0].policy_fp["engine"] >= 60      # day 0: no history (all projections 0): every slot still filled
    m = rp.metrics(days, ["engine", "engine_no_p"], base="engine")
    assert m["n_team_days"] == 14 and m["recorded_match"] == 100.0
    e = m["policies"]["engine"]
    assert e["vs_actual"]["v"] > 0 and e["vs_best"]["v"] <= 0 and m["policies"]["actual"]["right_pct"]["v"] <= 100
    assert m["policies"]["engine_no_p"]["vs_base"]["fp"]["v"] == pytest.approx(0.0)
    ids = rp.save(con, days, m, [rp.POLICIES["engine"], rp.POLICIES["engine_no_p"]], "t", "validation", 2027,
                  [START.isoformat()], "all", NOW)
    assert len(ids) == 3
    from engine import scoreboard
    data = scoreboard.collect(con, {}, {}, NOW)
    assert len(data["replay"]["latest"]) == 3 and len(data["replay"]["log"]) == 2
    page = scoreboard.render(data)
    assert "Lineup replay" in page and "/*DATA*/null" not in page


def test_starter_slots_from_espn_cache_or_recorded_lineups():
    con = replay_store()
    assert rp.starter_slots(con) == SLOTS
    con.execute("DELETE FROM meta")
    assert rp.starter_slots(con) == SLOTS               # the slots the recorded lineups used
