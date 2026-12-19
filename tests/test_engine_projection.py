"""engine.projection on synthetic games (no network, no real store)."""
from datetime import date, timedelta

import pytest

from engine import backtest as bt
from engine import projection as pj
from engine.history import Actual, Game, History, Target, TeamGame, week_of

START = date(2026, 11, 2)            # a Monday
PREV_START = date(2025, 11, 3)
A, B, STAR = 1, 2, 3


def build(lines: dict[int, list], start: date = START, season: int = 2027, prev: dict[int, list] | None = None,
          days: int | None = None) -> History:
    """Team 1 hosts team 2 every day. lines[pid][i] = (fp, minutes) for day i, or None (did not play).
    prev: the same for the previous season (2026)."""
    games, tgs = [], []

    def add(ls, st, s, gid0):
        n = days or max(len(v) for v in ls.values())
        for i in range(n):
            d = (st + timedelta(days=i)).isoformat()
            gid = gid0 + i
            tgs.extend([TeamGame(gid, s, d, d + "T19:00:00", i + 1, 1, 2, True, True),
                        TeamGame(gid, s, d, d + "T19:00:00", i + 1, 2, 1, False, True)])
            for pid, seq in ls.items():
                x = seq[i] if i < len(seq) else None
                fp, mins = x if x else (0.0, 0.0)
                games.append(Game(pid, gid, s, d, d + "T19:00:00", i + 1, 1, 2, True, float(mins), True, float(fp),
                                  {}))

    add(lines, start, season, 1000)
    if prev:
        add(prev, PREV_START, season - 1, 5000)
    return History(games, tgs)


def target(h: History, pid: int, day: int, team_out=()) -> tuple:
    d = (START + timedelta(days=day)).isoformat()
    t = Target(pid, 1000 + day, 2027, d, day + 1, week_of(d), 1, 2, True, None, tuple(team_out))
    return h.view((START + timedelta(days=day - 1)).isoformat()), t


def test_steady_player_projects_his_rate_times_minutes():
    h = build({A: [(30.0, 30.0)] * 10})
    v, t = target(h, A, 10)
    pp = pj.Projection().parts(v, t)
    assert pp.minutes == pytest.approx(30.0)
    assert pp.fpm == pytest.approx(1.0)              # league rate is his rate: the prior changes nothing
    assert pp.fp == pytest.approx(30.0)
    assert pp.tm_mult == 1.0 and pp.ret_mult == 1.0


def test_last_season_rate_is_the_prior():
    # This season: 1 FP/min for A (5 games), the league is pulled up by B at 2 FP/min. Last season A ran 2 FP/min.
    lines = {A: [(20.0, 20.0)] * 5, B: [(60.0, 30.0)] * 5}
    with_prev = build(lines, prev={A: [(60.0, 30.0)] * 30})
    league_only = pj.Projection(last_season=0.0)
    own = pj.Projection()
    v, t = target(with_prev, A, 5)
    assert own.parts(v, t).fpm > league_only.parts(v, t).fpm
    # No previous season: the league rate is the prior either way.
    h = build(lines)
    v, t = target(h, A, 5)
    assert own.parts(v, t).fpm == pytest.approx(league_only.parts(v, t).fpm)


def test_minutes_follow_a_role_change():
    h = build({A: [(20.0, 20.0)] * 12 + [(36.0, 36.0)] * 3})
    v, t = target(h, A, 15)
    pp = pj.Projection().parts(v, t)
    season = (12 * 20 + 3 * 36) / 15
    assert season < pp.minutes < 36.0
    assert pp.minutes > pj.Projection(**{**pj.MIDDLE}).parts(v, t).minutes     # the trend reacts faster


def test_teammate_out_uses_his_own_split_against_games_with_the_star():
    # STAR (40 FP) sits days 5-9; A scores 30 with him and 40 without.
    star = [(40.0, 34.0)] * 5 + [None] * 5 + [(40.0, 34.0)] * 6
    a = [(30.0, 30.0)] * 5 + [(40.0, 34.0)] * 5 + [(30.0, 30.0)] * 6
    h = build({A: a, STAR: star})
    m = pj.Projection()
    v, t = target(h, A, 16, team_out=(STAR,))
    pp = m.parts(v, t)
    assert pp.tm_mult > 1.05
    v, t0 = target(h, A, 16)
    assert m.parts(v, t0).tm_mult == 1.0
    # A teammate under the star threshold changes nothing.
    weak = build({A: a, STAR: [(10.0, 15.0) if x else None for x in star]})
    v, t = target(weak, A, 16, team_out=(STAR,))
    assert m.parts(v, t).tm_mult == 1.0


def test_return_ramp_after_a_long_absence():
    a = [(30.0, 30.0)] * 8 + [None] * 4 + [(30.0, 30.0)]
    h = build({A: a, B: [(20.0, 25.0)] * 16})
    m = pj.Projection()
    v, t = target(h, A, 13)              # second game back after missing 4 team games
    assert m.parts(v, t).ret_mult == pytest.approx(0.9)
    a2 = [(30.0, 30.0)] * 8 + [None] * 4 + [(30.0, 30.0)] * 4
    v, t = target(build({A: a2, B: [(20.0, 25.0)] * 16}), A, 16)    # fifth game back: ramp over
    assert m.parts(v, t).ret_mult == 1.0


def test_range_comes_from_its_own_scored_errors():
    h = build({A: [(30.0, 30.0)] * 6 + [(10.0, 30.0), (50.0, 30.0)] * 3})
    m = pj.Projection()
    v, t = target(h, A, 12)
    p = m.predict(v, t)
    assert p.lo < p.fp < p.hi                        # before any errors: his own spread
    # Feed RESID_MIN scored games, all 10 FP above the projection.
    train = []
    for i in range(pj.RESID_MIN):
        tt = Target(A, 90000 + i, 2027, t.date, t.period, t.week, 1, 2, True)
        m._pending[(A, tt.game_id)] = 30.0
        train.append((tt, Actual(40.0, 30.0, True)))
    m.fit(v, train)
    p2 = m.predict(v, t)
    assert p2.lo > p2.fp                             # the learned errors say he beats the projection
    assert p2.hi == pytest.approx(p2.lo)


def test_unknown_parameter_is_refused_and_models_are_registered():
    with pytest.raises(TypeError):
        pj.Projection(m5=0.2)
    assert {"engine", "middle"} <= set(bt.MODELS)
    assert bt.MODELS["engine"]().name == "engine"
    assert bt.MODELS["middle"]().params["range_mode"] == "own"


def test_warmup_weeks_are_walked_but_not_scored():
    h = build({A: [(30.0 + (i % 4), 30.0) for i in range(28)], B: [(20.0 + (i % 3), 25.0) for i in range(28)]})
    weeks = [(2027, week_of(START + timedelta(days=7 * k))) for k in range(4)]

    class Count(bt.Model):
        name = "count"

        def __init__(self):
            super().__init__()
            self.weeks_seen = set()

        def predict(self, view, t):
            self.weeks_seen.add(t.week)
            return bt.Pred(1.0)

    c = Count()
    r = bt.run(h, [c], weeks[3:], "next_day", warmup=weeks[1:3])
    assert {x.t.week for x in r.rows} == {weeks[3][1]}
    assert c.weeks_seen == {w for _, w in weeks[1:]}
    assert r.weeks == weeks[3:]


@pytest.mark.parametrize("horizon", bt.HORIZONS)
def test_engine_runs_in_the_harness(horizon):
    h = build({A: [(30.0 + (i % 4), 30.0) for i in range(28)], B: [(20.0 + (i % 3), 25.0) for i in range(28)]})
    weeks = [(2027, week_of(START + timedelta(days=7 * k))) for k in range(1, 4)]
    r = bt.run(h, [bt.SeasonAverage(), bt.MODELS["middle"](), bt.MODELS["engine"]()], weeks, horizon)
    m = bt.metrics(r)
    assert m["n_games"] > 20
    assert m["models"]["engine"]["mae"]["v"] < 3.0
    assert "coverage80" in m["models"]["engine"]
