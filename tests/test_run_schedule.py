import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import league_settings as ls  # noqa: E402
from core.run_schedule import (CLUSTER_SPAN, MIN_GAP, POST_FINAL, POST_FINAL_GRACE, PRE_LOCK,  # noqa: E402
                               RECHECK_BEFORE, PlannedRun, RunState, next_run, plan_for, plan_runs, post_final_run,
                               record_full_run, recheck_runs, runs_on, select_run, set_recompute_pending, tip_clusters,
                               waits_for_rollover)
from core.timing import GAME_LENGTH, Slate  # noqa: E402

D = datetime(2026, 12, 14)          # a Monday


def at(h, m=0, day=0):
    return D + timedelta(days=day, hours=h, minutes=m)


def wall(h, m, day, tz):
    """h:m on D+day in time zone `tz`, as a machine-local naive datetime (how core.timing keeps times)."""
    from zoneinfo import ZoneInfo
    return datetime(2026, 12, 14 + day, h, m, tzinfo=ZoneInfo(tz)).astimezone().replace(tzinfo=None)


# ---------------- tip clusters ----------------

def test_tips_within_the_span_of_the_first_tip_share_a_cluster():
    tips = [at(19), at(19), at(19, 30), at(20), at(21), at(22), at(22, 30)]
    assert tip_clusters(tips) == [[at(19), at(19, 30)], [at(20)], [at(21)], [at(22), at(22, 30)]]


def test_half_hourly_tips_do_not_chain_into_one_cluster():
    tips = [at(19) + timedelta(minutes=30 * i) for i in range(8)]          # 19:00 .. 22:30
    cl = tip_clusters(tips)
    assert [c[0] for c in cl] == [at(19), at(20), at(21), at(22)]
    assert all(c[-1] - c[0] <= CLUSTER_SPAN for c in cl)


def test_unsorted_input_and_empty_slate():
    assert tip_clusters([at(22), at(19)]) == [[at(19)], [at(22)]]
    assert tip_clusters([]) == []


# ---------------- re-check times ----------------

def test_one_recheck_45_minutes_before_each_cluster_until_its_first_tip():
    s = Slate(60, [at(12), at(19), at(19, 30), at(22)], False)
    runs = recheck_runs(s)
    assert [(r.at, r.until) for r in runs] == [(at(11, 15), at(12)), (at(18, 15), at(19)), (at(21, 15), at(22))]
    assert RECHECK_BEFORE == timedelta(minutes=45) and {r.kind for r in runs} == {PRE_LOCK}
    assert runs[1].tips == (at(19), at(19, 30)) and "19:00-19:30" in runs[1].label


# ---------------- post-final timing ----------------

def test_post_final_waits_for_0130_league_time_after_an_early_finish():
    s = Slate(60, [at(19), at(22)], False)                               # est. final 00:45
    r = post_final_run(s)
    assert r.kind == POST_FINAL and r.at == wall(1, 30, 1, "US/Eastern")
    assert r.until == r.at + POST_FINAL_GRACE


def test_post_final_waits_for_the_last_game_after_a_late_tip():
    s = Slate(60, [at(19), at(23)], False)                               # est. final 01:45
    assert post_final_run(s).at == at(23) + GAME_LENGTH > wall(1, 30, 1, "US/Eastern")


def test_post_final_reads_the_league_time_zone():
    ls.activate(replace(ls.DEFAULT, timezone="US/Pacific"))
    s = Slate(60, [wall(13, 0, 0, "US/Pacific")], False)                 # afternoon game, Pacific league
    assert post_final_run(s).at == wall(1, 30, 1, "US/Pacific")


def test_no_games_no_runs():
    assert post_final_run(Slate(61, [], False)) is None and plan_runs([Slate(61, [], False)]) == []


# ---------------- plan from the league's pro schedule ----------------

def ms(dt):
    return int(dt.timestamp() * 1000)


def league():
    # Period 60 = Mon: 19:00, 19:30 (same game listed by both teams), 22:00. Period 61: off. Period 62 = Wed 19:00.
    sched = {1: {"60": [{"id": 1, "date": ms(at(19))}], "62": [{"id": 4, "date": ms(at(19, day=2))}]},
             2: {"60": [{"id": 1, "date": ms(at(19))}, {"id": 2, "date": ms(at(19, 30))}]},
             3: {"60": [{"id": 3, "date": ms(at(22))}]}}
    return SimpleNamespace(scoringPeriodId=60, pro_schedule=sched)


def test_plan_for_covers_yesterday_today_and_skips_off_days():
    plan = plan_for(league())
    kinds = [(r.kind, r.at) for r in plan]
    assert kinds == [(PRE_LOCK, at(18, 15)), (PRE_LOCK, at(21, 15)), (POST_FINAL, wall(1, 30, 1, "US/Eastern")),
                     (PRE_LOCK, at(18, 15, day=2)), (POST_FINAL, wall(1, 30, 3, "US/Eastern"))]
    today = runs_on(plan, D.date())
    assert [r.kind for r in today] == [PRE_LOCK, PRE_LOCK]
    assert runs_on(plan, (D + timedelta(days=1)).date())[0].kind == POST_FINAL


# ---------------- run selection ----------------

PLAN = plan_runs([Slate(60, [at(19), at(19, 30), at(22)], False)])      # 18:15, 21:15, post-final ~01:30


def test_nothing_due_before_the_first_recheck():
    assert select_run(PLAN, at(18), set()) == (None, [])
    assert next_run(PLAN, at(18), set()).at == at(18, 15)


def test_the_due_recheck_runs_once():
    run, passed = select_run(PLAN, at(18, 20), set())
    assert run.at == at(18, 15) and passed == []
    assert select_run(PLAN, at(18, 25), {run.key}) == (None, [])


def test_a_recheck_is_useless_after_its_first_tip():
    assert select_run(PLAN, at(19, 5), set()) == (None, [])


def test_missed_runs_collapse_into_the_latest():
    plan = plan_runs([Slate(60, [at(19), at(19, 25)], False)])          # one cluster: 18:15
    plan += [PlannedRun(PRE_LOCK, at(18, 40), at(19, 25), 60, (at(19, 25),))]
    run, passed = select_run(plan, at(18, 45), set())
    assert run.at == at(18, 40) and [r.at for r in passed] == [at(18, 15)]


def test_post_final_runs_after_midnight_within_its_grace():
    pf = PLAN[-1]
    assert select_run(PLAN, pf.at + timedelta(minutes=2), set())[0] is pf
    assert select_run(PLAN, pf.at + POST_FINAL_GRACE, set()) == (None, [])


def test_a_recent_full_run_covers_the_due_run():
    run, covered = select_run(PLAN, at(18, 20), set(), last_full=at(18, 15) - MIN_GAP + timedelta(minutes=1))
    assert run is None and [r.at for r in covered] == [at(18, 15)]
    run, _ = select_run(PLAN, at(18, 20), set(), last_full=at(17, 30))     # morning report long ago
    assert run.at == at(18, 15)


# ---------------- state ----------------

def test_state_round_trip_prunes_old_keys_and_tracks_pending_recompute(tmp_path):
    st = RunState()
    st.set_plan(PLAN, at(12))
    old = PlannedRun(PRE_LOCK, at(18, day=-10), at(19, day=-10), 50, (at(19, day=-10),))
    st.done = {PLAN[0].key: "ran 18:15", old.key: "ran"}
    st.save(at(20), tmp_path)
    back = RunState.load(tmp_path)
    assert back.runs() == PLAN and set(back.done) == {PLAN[0].key}
    assert back.plan_fresh(at(14)) and not back.plan_fresh(at(16))
    set_recompute_pending(at(20), tmp_path)
    assert RunState.load(tmp_path).recompute_pending
    record_full_run(at(20, 5), tmp_path)
    back = RunState.load(tmp_path)
    assert not back.recompute_pending and back.last_full_at() == at(20, 5) and back.runs() == PLAN


def test_post_final_waits_for_the_matchup_rollover_only_at_a_boundary():
    # Mid-week: ESPN on Wed (58), matchup runs to Sun (61), the window targets Thu (59): run now.
    assert not waits_for_rollover(59, [58, 59, 60, 61])
    # Sunday night: ESPN still on Sun (61, the matchup's last day), the window targets Mon (62, next matchup).
    assert waits_for_rollover(62, [61])
    # After ESPN's overnight rollover: Mon is the current matchup's first day.
    assert not waits_for_rollover(62, list(range(62, 69)))
