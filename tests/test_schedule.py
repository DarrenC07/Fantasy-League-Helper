import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.waiver_scout import per_period_limit  # noqa: E402
from core.schedule import build_calendar, calendar_weeks  # noqa: E402

OPENER = date(2026, 10, 20)  # Tuesday, period 1 of the live league
# Live scheduleSettings shape: 18 one-unit regular matchups, R1 one unit, R2 and final two units.
UNITS = {str(m): [m] for m in range(1, 20)} | {"20": [20, 21], "21": [22, 23]}
FINAL = 167
ALL_STAR = set(range(123, 127))  # Feb 19-22 2027: no games


def live_calendar(known=None):
    game_days = set(range(1, FINAL + 1)) - ALL_STAR
    return build_calendar(UNITS, OPENER, FINAL, game_days, known=known, playoff_from=19)


def test_weeks_start_with_partial_opener():
    weeks = calendar_weeks(OPENER, 20)
    assert weeks[0] == list(range(1, 7))           # Tue-Sun
    assert weeks[1] == list(range(7, 14))
    assert weeks[-1] == list(range(14, 21))


def test_live_calendar_matches_espn_and_ends_on_final_period():
    known = {1: list(range(1, 7)), 7: list(range(42, 49)), 8: [49, 50]}  # ESPN matchup_ids (8 in progress)
    cal = live_calendar(known)
    assert cal.verified, cal.notes
    assert cal.periods(8) == list(range(49, 56))
    assert cal.days(18) == 14                     # All-Star week folded into the next
    assert cal.periods(18)[0] == 119
    assert cal.days(19) == 7                      # R1 = 1 week
    assert cal.days(20) == 14 and cal.days(21) == 14
    assert cal.periods(21)[-1] == FINAL
    assert cal.matchup_of(50) == 8


def test_mismatch_with_espn_is_not_verified():
    cal = live_calendar({3: list(range(15, 22))})  # ESPN says matchup 3 starts a day later
    assert not cal.verified
    assert "matchup 3" in cal.notes[-1]


def test_remaining_from_today():
    assert live_calendar().remaining(8, 53) == [53, 54, 55]


def test_acquisition_limit_scales_with_matchup_days():
    assert per_period_limit(1.0, 7) == 7
    assert per_period_limit(1.0, 14) == 14       # playoff R2 / final
    assert per_period_limit(1.0, 6) == 6         # opener week
    assert per_period_limit(1.0, 0) == 7         # calendar unknown: old default
