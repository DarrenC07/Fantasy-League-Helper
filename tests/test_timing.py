import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import league_settings as ls  # noqa: E402
from core.timing import decision_window, roster_deadline, roster_window  # noqa: E402


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def league(official_today=False):
    # Period 49 = Mon Dec 7: tips 19:00 and 22:00. Period 50: no games. Period 51 = Wed: 19:30.
    mon1, mon2 = datetime(2026, 12, 7, 19), datetime(2026, 12, 7, 22)
    wed = datetime(2026, 12, 9, 19, 30)
    sched = {
        1: {"49": [{"id": 1, "date": ms(mon1), "statsOfficial": official_today}],
            "51": [{"id": 3, "date": ms(wed), "statsOfficial": False}]},
        2: {"49": [{"id": 2, "date": ms(mon2), "statsOfficial": official_today}]},
        3: {"49": [{"id": 1, "date": ms(mon1), "statsOfficial": official_today}]},  # same game, other team
    }
    return SimpleNamespace(scoringPeriodId=49, pro_schedule=sched)


def test_before_first_tip_targets_today():
    w = decision_window(league(), datetime(2026, 12, 7, 12))
    assert (w.phase, w.target_period, w.stats_final_through) == ("before_lock", 49, 48)
    assert w.closes_at == datetime(2026, 12, 7, 19)
    assert len(w.target_slate.tips) == 2  # duplicate game across two teams counted once


def test_mid_slate_is_live_and_stats_partial():
    w = decision_window(league(), datetime(2026, 12, 7, 20))
    assert (w.phase, w.target_period, w.stats_final_through) == ("games_live", 49, 48)
    assert w.closes_at == datetime(2026, 12, 7, 22)  # late tip still editable


def test_late_night_waits_for_last_game_to_finish():
    # 23:30: last game tipped 22:00, probably still going -> stats not final yet, but nothing about today can move:
    # decisions aim at the next game day with a deadline still ahead (Dec 14: trade ideas were stamped 22:00).
    w = decision_window(league(), datetime(2026, 12, 7, 23, 30))
    assert (w.phase, w.stats_final_through, w.target_period) == ("all_tipped", 48, 51)
    assert w.closes_at == datetime(2026, 12, 9, 19, 30)
    assert "all tipped" in w.describe(datetime(2026, 12, 7, 23, 30))


def test_live_deadline_is_the_next_unlocked_tip():
    lg = league()
    lg.pro_schedule[4] = {"49": [{"id": 4, "date": ms(datetime(2026, 12, 7, 21)), "statsOfficial": False}]}
    w = decision_window(lg, datetime(2026, 12, 7, 20))
    assert w.phase == "games_live" and w.closes_at == datetime(2026, 12, 7, 21)


def test_after_final_targets_next_game_day_skipping_off_days():
    w = decision_window(league(), datetime(2026, 12, 8, 1, 30))
    assert (w.phase, w.target_period, w.stats_final_through) == ("stats_final", 51, 49)
    assert w.closes_at == datetime(2026, 12, 9, 19, 30)


def test_official_flag_ends_slate_early():
    w = decision_window(league(official_today=True), datetime(2026, 12, 7, 23, 30))
    assert w.phase == "stats_final" and w.target_period == 51


# ---------------- the roster lock: adds, drops, IR moves and trades ----------------

def first_tip_lock():
    ls.activate(replace(ls.DEFAULT, roster_lock="FIRSTGAME_SCORINGPERIOD", lineup_lock="INDIVIDUAL_GAME"))


def test_until_the_first_tip_rosters_and_lineups_share_the_window():
    first_tip_lock()
    w = decision_window(league(), datetime(2026, 12, 7, 12))
    assert roster_window(league(), w) is w and not w.rosters_locked


def test_after_the_first_tip_roster_moves_are_for_the_next_game_day():
    first_tip_lock()
    lg, now = league(), datetime(2026, 12, 7, 20)
    w = decision_window(lg, now)
    r = roster_window(lg, w)
    assert (w.target_period, w.closes_at) == (49, datetime(2026, 12, 7, 22))            # the lineup: the next tip
    assert r.rosters_locked and (r.target_period, r.stats_final_through) == (51, 48)    # nobody plays on 50
    assert r.closes_at == r.target_slate.first_tip == datetime(2026, 12, 9, 19, 30)
    text = r.describe(now)
    assert "locked" in text and "19:00" in text and "Wed Dec 09" in text and "19:30" in text


def test_once_every_game_has_tipped_both_windows_are_the_next_day_again():
    first_tip_lock()
    w = decision_window(league(), datetime(2026, 12, 7, 23, 30))
    assert roster_window(league(), w) is w


def test_any_other_roster_lock_keeps_the_lineups_window():
    for lock in ("INDIVIDUAL_GAME", ""):
        ls.activate(replace(ls.DEFAULT, roster_lock=lock))
        w = decision_window(league(), datetime(2026, 12, 7, 20))
        assert roster_window(league(), w) is w
        assert roster_deadline(league(), 49, datetime(2026, 12, 7, 22)) == datetime(2026, 12, 7, 22)


def test_a_player_with_a_late_game_has_to_be_added_before_the_days_first_tip():
    first_tip_lock()
    assert roster_deadline(league(), 49, datetime(2026, 12, 7, 22)) == datetime(2026, 12, 7, 19)
    assert roster_deadline(league(), 50, None) is None


def test_the_live_window_speaks_of_the_lineup_only():
    now = datetime(2026, 12, 7, 20)
    assert "started or benched" in decision_window(league(), now).describe(now)
