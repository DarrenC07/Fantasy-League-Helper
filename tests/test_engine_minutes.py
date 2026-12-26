"""engine.minutes: projected minutes that know who is out (synthetic data, no network)."""
from datetime import date, timedelta

import pytest

from engine import backtest as bt
from engine import minutes as mi
from engine.history import Game, History, Target, TeamGame

START = date(2026, 11, 2)
PG, SG, C = 1, 2, 5


def league(lines: dict[int, list], positions: dict[int, int]) -> History:
    """Team 1 plays every day. lines[pid][i] = minutes on day i (None: did not play); everyone scores 1 FP a minute."""
    games, tgs = [], []
    for i in range(max(map(len, lines.values()))):
        d, gid = (START + timedelta(days=i)).isoformat(), 1000 + i
        tgs += [TeamGame(gid, 2027, d, d + "T19:00:00", i + 1, 1, 2, True, True)]
        for pid, seq in lines.items():
            m = seq[i] if i < len(seq) else None
            if m:
                games.append(Game(pid, gid, 2027, d, d + "T19:00:00", i + 1, 1, 2, True, float(m), True, float(m), {}))
    return History(games, tgs, positions=positions)


def project(h: History, pid: int, i: int, out=()) -> bt.Pred:
    d = (START + timedelta(days=i)).isoformat()
    t = Target(pid, 1000 + i, 2027, d, i + 1, START.isoformat(), 1, 2, True, None, tuple(out))
    return mi.MinutesProjection().predict(h.view(bt.day_before(d)), t)


LINES = {1: [24] * 13, 2: [34] * 13, 3: [34] * 13, 4: [8] * 13}
POS = {1: PG, 2: SG, 3: C, 4: SG}


def test_a_steady_player_is_projected_at_his_minutes():
    p = project(league(LINES, POS), 1, 12)
    assert p.minutes == pytest.approx(24, abs=1.5)
    assert p.fp == pytest.approx(p.minutes, rel=0.02)          # 1 FP a minute


def test_an_absent_rotation_player_frees_minutes_for_his_position_first():
    h = league(LINES, POS)
    base = project(h, 1, 12).minutes
    near, far, bench = (project(h, 1, 12, [q]).minutes - base for q in (2, 3, 4))
    assert near > far > 0.5
    assert bench == 0                                           # 8 minutes a night: not a rotation player


def test_minutes_he_already_picked_up_are_not_added_again():
    fresh = league(LINES, POS)
    long_out = league({**LINES, 2: [34] * 8}, POS)              # 2 has been out for the last 4 games
    first_night = project(fresh, 1, 12, [2]).minutes - project(fresh, 1, 12).minutes
    fifth_night = project(long_out, 1, 12, [2]).minutes - project(fresh, 1, 12).minutes
    assert first_night > fifth_night >= 0


def test_long_absence_and_trade():
    h = league({**LINES, 1: [24] * 6}, POS)                     # six team games missed
    assert project(h, 1, 12).minutes < project(league(LINES, POS), 1, 12).minutes
    d = (START + timedelta(days=12)).isoformat()
    moved = Target(1, 1012, 2027, d, 13, START.isoformat(), 9, 2, True)
    x = dict(zip(mi.FEATURES, mi.MinutesProjection().features(h.view(bt.day_before(d)), moved)))
    assert x["missed"] == 0                                     # no game for the new team yet: not an absence


def test_no_games_yet_gives_no_projection():
    assert project(league({**LINES, 1: []}, POS), 1, 12) is None


def test_fit_learns_the_minutes_of_the_seasons_it_is_given():
    h = league({p: [m + (i % 3) for i in range(30)] for p, m in ((1, 12), (2, 34), (3, 20), (4, 27))}, POS)
    coef = {hz: mi.fit(h, (2027,), hz) for hz in bt.HORIZONS}
    assert all(set(c) == {"base", *mi.FEATURES} for c in coef.values())
    m = mi.MinutesProjection(coef=coef)
    d = (START + timedelta(days=29)).isoformat()
    for pid, want in ((1, 12), (2, 34)):
        t = Target(pid, 1029, 2027, d, 30, START.isoformat(), 1, 2, True)
        assert m.predict(h.view(bt.day_before(d)), t).minutes == pytest.approx(want + 2, abs=1.5)


def test_days_ahead_have_their_own_weights():
    # Tonight's full list of absences is known; days ahead only those already running, so the same list means less.
    h = league(LINES, POS)
    flat = dict.fromkeys(mi.FEATURES, 0.0)
    m = mi.MinutesProjection(coef={"next_day": {"base": 20.0, **flat}, "week": {"base": 25.0, **flat}})
    d = (START + timedelta(days=12)).isoformat()
    for source, want in (("box_score", 20), ("news", 20), ("ongoing_at_cutoff", 25)):
        t = Target(1, 1012, 2027, d, 13, START.isoformat(), 1, 2, True, None, (), source)
        assert m.predict(h.view(bt.day_before(d)), t).minutes == want


def test_it_runs_in_the_harness_next_to_the_engine():
    h = league({p: [m + (i % 4) for i in range(28)] for p, m in ((1, 24), (2, 34), (3, 30))}, POS)
    models = [bt.MODELS["engine"](), bt.MODELS["engine_min"]()]
    r = bt.run(h, models, [(2027, "2026-11-16"), (2027, "2026-11-23")], "week")
    assert r.models == ["engine", "engine_min"] and len(r.rows) == 42
