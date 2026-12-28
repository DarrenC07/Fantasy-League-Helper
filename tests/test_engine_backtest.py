"""engine.history and engine.backtest on synthetic games (no network, no real store)."""
import json
from datetime import date, datetime, timedelta

import pytest

from engine import backtest as bt
from engine import store
from engine.history import Game, History, Target, TeamGame, week_of

START = date(2026, 11, 2)          # a Monday
NOW = datetime(2026, 12, 18, 12, 0)
GOOD, STAR, OTHER = 1, 2, 3


def fp_of(pid: int, day: int) -> float:
    return {GOOD: 20.0 + (day % 3), STAR: 40.0, OTHER: 10.0 + (day % 5)}[pid]


def make_history(days: int = 28, star_out: range = range(15, 21), final_days: int | None = None,
                 star_played_before: bool = True) -> History:
    """Team 1 (GOOD, STAR) hosts team 2 (OTHER) every day. STAR sits the days in star_out."""
    games, tgs = [], []
    final_days = days if final_days is None else final_days
    for i in range(days):
        d = (START + timedelta(days=i)).isoformat()
        gid = 1000 + i
        fin = i < final_days
        tgs += [TeamGame(gid, 2027, d, d + "T19:00:00", i + 1, 1, 2, True, fin),
                TeamGame(gid, 2027, d, d + "T19:00:00", i + 1, 2, 1, False, fin)]
        if not fin:
            continue
        for pid, team, opp, home in ((GOOD, 1, 2, True), (STAR, 1, 2, True), (OTHER, 2, 1, False)):
            sits = pid == STAR and (i in star_out or not star_played_before and i < 3)
            mins = 0.0 if sits else 30.0
            games.append(Game(pid, gid, 2027, d, d + "T19:00:00", i + 1, team, opp, home, mins, pid != OTHER,
                              0.0 if sits else fp_of(pid, i), {}))
    return History(games, tgs)


class Spy(bt.Model):
    name = "spy"

    def __init__(self, horizon):
        super().__init__()
        self.horizon = horizon
        self.seen_fit = []

    def fit(self, view, train):
        self.seen_fit.append((view.through, max((t.date for t, _ in train), default=None)))

    def predict(self, view, t):
        limit = t.date if self.horizon == "next_day" else t.week
        for pid in (GOOD, STAR, OTHER):
            for g in view.games(pid, played_only=False):
                assert g.date < limit, f"leak: saw {g.date} predicting {t.date}"
            assert all(tg.date < limit for tg in view.team_games(t.season, 1))
        assert view.game_players(t.game_id) == []
        return bt.Pred(1.0)


@pytest.mark.parametrize("horizon", bt.HORIZONS)
def test_walk_forward_never_sees_the_target_day(horizon):
    h = make_history()
    weeks = [(2027, week_of(START + timedelta(days=7 * k))) for k in range(4)]
    spy = Spy(horizon)
    r = bt.run(h, [bt.SeasonAverage(), spy], weeks, horizon)
    assert r.rows and all("spy" in x.preds for x in r.rows)
    for through, last_train in spy.seen_fit:            # fit sees only days and outcomes before the week
        assert last_train is None or last_train <= through


def test_season_average_and_min_prior():
    h = make_history()
    r = bt.run(h, [bt.SeasonAverage()], [(2027, week_of(START + timedelta(days=7)))], "next_day")
    first = next(x for x in r.rows if x.t.player_id == GOOD)
    assert first.t.date == (START + timedelta(days=7)).isoformat()
    assert first.preds["season_avg"].fp == pytest.approx(sum(fp_of(GOOD, i) for i in range(7)) / 7)
    r0 = bt.run(h, [bt.SeasonAverage()], [(2027, week_of(START))], "next_day")
    assert min(x.t.date for x in r0.rows) == (START + timedelta(days=5)).isoformat()   # 5 prior games needed


class Oracle(bt.Model):
    """Test-only: knows the answer (built from the synthetic formula, not from the view)."""
    name = "oracle"

    def predict(self, view, t):
        i = (date.fromisoformat(t.date) - START).days
        v = fp_of(t.player_id, i)
        return bt.Pred(v, None, v - 1, v + 1)


def test_metrics_perfect_model_and_paired_difference():
    h = make_history()
    weeks = [(2027, week_of(START + timedelta(days=7 * k))) for k in (1, 2, 3)]
    r = bt.run(h, [bt.SeasonAverage(), Oracle()], weeks, "next_day")
    m = bt.metrics(r, baseline="season_avg")
    o, b = m["models"]["oracle"], m["models"]["season_avg"]
    assert o["mae"]["v"] == pytest.approx(0) and o["bias"]["v"] == pytest.approx(0)
    assert o["weekly_err"]["v"] == pytest.approx(0)
    assert o["coverage80"]["v"] == pytest.approx(100)
    assert o["mae"]["diff"]["v"] == pytest.approx(-b["mae"]["v"])
    assert o["mae"]["diff"]["hi"] < 0                      # better than the baseline beyond the noise
    assert m["ranking"]["ranking_all"]["oracle"]["v"] == pytest.approx(100)
    assert b["mae"]["lo"] <= b["mae"]["v"] <= b["mae"]["hi"]
    assert {w["week"] for w in m["per_week"]} == {w for _, w in weeks}
    json.dumps(m)                                         # storable


def test_bias_sign_is_actual_minus_predicted():
    class Low(bt.Model):
        name = "low"

        def predict(self, view, t):
            return bt.Pred(0.0)

    h = make_history()
    r = bt.run(h, [Low()], [(2027, week_of(START + timedelta(days=7)))], "next_day")
    assert bt.metrics(r)["models"]["low"]["bias"]["v"] > 0


def test_split_weeks_holds_out_the_last_two_complete_weeks():
    h = make_history(days=35, final_days=31)            # week 5 is not complete
    sp = bt.split_weeks(h, 2027, (2027,))
    weeks = [week_of(START + timedelta(days=7 * k)) for k in range(5)]
    assert sp["holdout"] == [(2027, weeks[2]), (2027, weeks[3])]
    assert sp["validation"] == [(2027, weeks[0]), (2027, weeks[1])]


def test_stale_weeks_flags_a_finished_week_missing_from_the_store():
    h = make_history(days=35, final_days=31)            # week 5 is not complete
    last = week_of(START + timedelta(days=28))
    assert bt.stale_weeks(h, 2027, (START + timedelta(days=33)).isoformat()) == []       # still being played
    assert bt.stale_weeks(h, 2027, (START + timedelta(days=36)).isoformat()) == [last]


def test_reserved_weeks_stay_shut_until_both_are_final(monkeypatch):
    wk = [week_of(START + timedelta(days=7 * i)) for i in range(5)]
    monkeypatch.setattr(bt, "RESERVED_WEEKS", (wk[3], wk[4]))
    today = (START + timedelta(days=30)).isoformat()
    h = make_history(days=35, final_days=28)            # the first reserved week is over, the second isn't
    sp = bt.split_weeks(h, 2027, (2027,))
    assert [w for _, w in sp["validation"]] == wk[:3] and [w for _, w in sp["holdout"]] == [wk[3]]
    assert bt.stale_weeks(h, 2027, today) == [wk[4]]                    # every --holdout run refuses
    done = make_history(days=42, final_days=42)         # later weeks don't push them back into validation
    sp = bt.split_weeks(done, 2027, (2027,))
    assert [w for _, w in sp["validation"]] == wk[:3] and [w for _, w in sp["holdout"]] == wk[3:5]
    assert bt.stale_weeks(done, 2027, (START + timedelta(days=43)).isoformat()) == []


def test_reserved_weeks_of_another_season_change_nothing(monkeypatch):
    monkeypatch.setattr(bt, "RESERVED_WEEKS", ("2031-01-06",))
    h = make_history(days=35, final_days=35)
    assert [w for _, w in bt.split_weeks(h, 2027, (2027,))["holdout"]] == bt.complete_weeks(h, 2027)[-2:]
    assert bt.stale_weeks(h, 2027, (START + timedelta(days=36)).isoformat()) == []


def test_final_without_period_or_box_score_is_not_a_missed_game():
    from engine.history import Game, History, TeamGame
    g = Game(1, 10, 2027, "2026-12-10", "2026-12-10T19:00:00", 52, 2, 3, True, 30.0, True, 25.0, {"PTS": 25})

    def tg(gid, d, period):
        return TeamGame(gid, 2027, d, d + "T19:00:00", period, 2, 3, True, True)

    h = History([g], [tg(10, "2026-12-10", 52), tg(11, "2026-12-11", None), tg(12, "2026-12-12", 54)])
    assert [t.game_id for t in h.view("2026-12-12").team_games(2027, 2)] == [10, 12]     # a missing box stays visible


def test_holdout_opens_once_per_phase():
    con = store.connect(":memory:")
    bt.open_holdout(con, "B", NOW)
    with pytest.raises(bt.HoldoutLocked):
        bt.open_holdout(con, "B", NOW)
    bt.open_holdout(con, "C", NOW)
    bt.open_holdout(con, "B", NOW, force=True)


def test_subgroups_return_and_teammate_out():
    h = make_history(star_out=range(15, 21))
    r = bt.run(h, [bt.SeasonAverage()], [(2027, week_of(START + timedelta(days=14))),
                                         (2027, week_of(START + timedelta(days=21)))], "next_day")
    by = {(x.t.player_id, x.t.date): x for x in r.rows}
    d = lambda i: (START + timedelta(days=i)).isoformat()
    assert "teammate_out" in by[(GOOD, d(16))].tags            # STAR (40 FP/G) sits
    assert "teammate_out" not in by[(GOOD, d(22))].tags
    assert "return" in by[(STAR, d(21))].tags and "return" in by[(STAR, d(23))].tags
    assert "return" not in by[(STAR, d(24))].tags              # 4th game back
    assert "starter" in by[(GOOD, d(16))].tags and "bench" in by[(OTHER, d(16))].tags


def test_week_horizon_knows_only_absences_running_at_the_cutoff():
    h = make_history(star_out=range(17, 21))                     # STAR sits from Wednesday of week 3
    wk3 = week_of(START + timedelta(days=14))
    r = bt.run(h, [bt.SeasonAverage()], [(2027, wk3)], "week")
    good = [x for x in r.rows if x.t.player_id == GOOD]
    assert good and all(x.t.team_out == () for x in good)       # not known on Monday
    h2 = make_history(star_out=range(13, 21))                    # already out on the Sunday before
    r2 = bt.run(h2, [bt.SeasonAverage()], [(2027, wk3)], "week")
    assert all(STAR in x.t.team_out for x in r2.rows if x.t.player_id == GOOD and x.t.date <= (
        START + timedelta(days=20)).isoformat())


def test_save_and_scoring_roundtrip():
    con = store.connect(":memory:")
    h = make_history()
    r = bt.run(h, [bt.SeasonAverage(), bt.RecentAverage(3)], [(2027, week_of(START + timedelta(days=7)))])
    ids = bt.save(con, r, bt.metrics(r), "test", NOW)
    assert len(ids) == 2
    row = con.execute("SELECT model, metrics FROM backtests WHERE bt_id = ?", (ids[1],)).fetchone()
    assert row[0] == "recent_avg" and "mae" in json.loads(row[1])
    store.save_scoring(con, {"PTS": 1.0, "STL": 4.0}, NOW)
    assert store.load_scoring(con) == {"PTS": 1.0, "STL": 4.0}


def test_history_load_from_store():
    con = store.connect(":memory:")
    con.execute("INSERT INTO nba_games VALUES (1, 2027, '2026-11-02', '2026-11-02T19:00:00', 1, 1, 2, 100, 90, "
                "'STATUS_FINAL', 2)")
    con.execute("INSERT INTO nba_games VALUES (2, 2027, '2026-11-03', '2026-11-03T19:00:00', 2, 1, 2, NULL, NULL, "
                "NULL, NULL)")
    con.execute("INSERT INTO player_games VALUES (7, 1, 2027, 1, 2, 31.0, 1, ?, NULL, NULL)",
                (json.dumps({"PTS": 20, "STL": 2}),))
    h = History.load(con, {"PTS": 1.0, "STL": 4.0})
    (g,) = h.view("2026-11-02").games(7)
    assert g.fp == 28.0 and g.team == 2 and g.opp == 1 and not g.home
    assert h.view("2026-11-01").games(7) == []
    assert len(h.team_sched[(2027, 1)]) == 2 and not h.team_sched[(2027, 1)][1].final
    assert isinstance(h.target_for(g), Target)


def test_scoreboard_collect_and_render():
    from engine import scoreboard
    con = store.connect(":memory:")
    h = make_history()
    weeks = [(2027, week_of(START + timedelta(days=7 * k))) for k in (1, 2, 3)]
    for hz in bt.HORIZONS:
        r = bt.run(h, [bt.SeasonAverage(), bt.RecentAverage(3)], weeks, hz)
        bt.save(con, r, bt.metrics(r), f"validation {hz}", NOW, "note <b>")
    data = scoreboard.collect(con, {"validation": weeks, "holdout": []}, {}, NOW)
    assert data["models"] == ["season_avg", "recent_avg"] and len(data["latest"]) == 4 and len(data["log"]) == 4
    page = scoreboard.render(data)
    assert page.startswith("<!DOCTYPE html>") and "/*DATA*/null" not in page and '"recent_avg"' in page
