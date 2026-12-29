"""Scoring-period (day) helpers and the league's matchup calendar. One scoring period = one NBA day.

ESPN's `scheduleSettings.matchupPeriods` maps each matchup to a list of schedule UNITS, not days.
A unit is one Mon-Sun calendar week (the opener's partial week is unit 1). A matchup with two units
is a 2-week matchup (e.g. 2-week playoff rounds). Where the season has more calendar weeks than
units, ESPN folds the extra week into a neighbour: the All-Star break week (fewest game days) is merged
with the week after it. Checked against a live league: 23 units over periods 1-167; merging the
All-Star week gives a 14-day matchup and a final ending exactly on ESPN's finalScoringPeriod, and the
started matchups match ESPN's own `matchup_ids`.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta


@dataclass
class MatchupCalendar:
    periods_by_matchup: dict[int, list[int]]
    playoff_from: int | None = None            # first playoff matchup id
    verified: bool = True                      # every started matchup matched ESPN's matchup_ids
    notes: list[str] = field(default_factory=list)

    def periods(self, matchup: int) -> list[int]:
        return self.periods_by_matchup.get(matchup, [])

    def days(self, matchup: int) -> int:
        return len(self.periods(matchup))

    def remaining(self, matchup: int, from_period: int) -> list[int]:
        return [p for p in self.periods(matchup) if p >= from_period]


def calendar_weeks(first_date: date, final_period: int) -> list[list[int]]:
    """Periods 1..final grouped into Mon-Sun weeks (period 1 = first_date)."""
    weeks, cur = [], []
    for p in range(1, final_period + 1):
        cur.append(p)
        if (first_date + timedelta(days=p - 1)).weekday() == 6:  # Sunday closes the week
            weeks.append(cur)
            cur = []
    if cur:
        weeks.append(cur)
    return weeks


def build_calendar(units_by_matchup: dict, first_date: date, final_period: int, game_days: set[int],
                   known: dict | None = None, playoff_from: int | None = None) -> MatchupCalendar:
    """Map ESPN's matchup units to scoring periods (pure: no ESPN calls).

    `game_days`: periods with at least one NBA game (to find the All-Star week).
    `known`: ESPN's matchup_ids (started matchups only); used to verify, never to extend.
    """
    units = {int(m): sorted(int(u) for u in us) for m, us in units_by_matchup.items()}
    n_units = max((u for us in units.values() for u in us), default=0)
    weeks = calendar_weeks(first_date, final_period)
    notes = []
    while len(weeks) > n_units > 0:
        # Fold the lightest week (fewest game days; the All-Star break) into the next one.
        i = min(range(len(weeks) - 1), key=lambda k: (sum(p in game_days for p in weeks[k]), k))
        notes.append(f"merged periods {weeks[i][0]}-{weeks[i][-1]} into the next week (fewest game days)")
        weeks[i:i + 2] = [weeks[i] + weeks[i + 1]]
    by_matchup = {m: [p for u in us if u <= len(weeks) for p in weeks[u - 1]] for m, us in sorted(units.items())}
    verified = True
    for m, ps in (known or {}).items():
        ps = sorted(int(p) for p in ps)
        got = by_matchup.get(int(m), [])
        if ps and (not got or ps[0] != got[0] or not set(ps) <= set(got)):
            verified = False
            notes.append(f"matchup {m}: ESPN has periods {ps[0]}-{ps[-1]}, calendar has "
                         + (f"{got[0]}-{got[-1]}" if got else "none"))
    return MatchupCalendar(by_matchup, playoff_from, verified, notes)


def matchup_calendar(league) -> MatchupCalendar | None:
    """The league's calendar, built once per League object. None if ESPN's settings can't be read."""
    cached = getattr(league, "_fm_calendar", None)
    if cached is not None:
        return cached
    from core.league_settings import from_league
    from core.timing import slate
    try:
        s = from_league(league)   # scheduleSettings + finalScoringPeriod, read once per run
        s1 = slate(league, 1)
    except Exception:  # noqa: BLE001 (any failure: fall back to the Sunday guess)
        return None
    if not s1.tips or not s.final_period or not s.matchup_units:
        return None
    final = s.final_period
    game_days = {p for p in range(1, final + 1) if slate(league, p).tips}
    cal = build_calendar(s.matchup_units, s1.first_tip.date(), final, game_days,
                         known=getattr(league, "matchup_ids", None), playoff_from=s.playoff_from)
    league._fm_calendar = cal
    return cal


def period_date(league, period: int) -> date | None:
    """Calendar date of a scoring period (period 1 = the opener's date, one period per day)."""
    from core.timing import slate
    s1 = slate(league, 1)
    return s1.first_tip.date() + timedelta(days=period - 1) if s1.tips else None


def remaining_matchup_periods(league, anchor: date) -> list[int]:
    """Scoring periods from the league's current period through the end of the current matchup.

    Uses the matchup calendar (real lengths, 2-week playoff rounds). If it can't be built or doesn't
    match ESPN's own matchup_ids, falls back to the old guess: extend to Sunday from `anchor`
    (= calendar date of league.scoringPeriodId).
    """
    cal = matchup_calendar(league)
    if cal and cal.verified and cal.periods(league.currentMatchupPeriod):
        return cal.remaining(league.currentMatchupPeriod, league.scoringPeriodId)
    days_to_sunday = 6 - anchor.weekday()
    known = [int(p) for p in league.matchup_ids.get(league.currentMatchupPeriod, [])]
    end = max([league.scoringPeriodId + days_to_sunday, *known])
    return list(range(league.scoringPeriodId, end + 1))


def matchup_of(league, period: int) -> int:
    """The matchup a scoring period belongs to (the league's current one when the calendar can't say)."""
    cal = matchup_calendar(league)
    hit = next((m for m, ps in cal.periods_by_matchup.items() if period in ps), None) if cal and cal.verified else None
    return hit or league.currentMatchupPeriod


def periods_from(league, period: int, anchor: date) -> list[int]:
    """Scoring periods from `period` through the end of its matchup. On a matchup's last evening the next game day is the
    next matchup's: then that one's. `anchor` as in `remaining_matchup_periods`."""
    left = [p for p in remaining_matchup_periods(league, anchor) if p >= period]
    if left:
        return left
    cal = matchup_calendar(league)
    return (cal.remaining(matchup_of(league, period), period) if cal and cal.verified else []) or [period]


def game_start(player, period: int) -> datetime | None:
    """Local start time of the player's game in that period, or None if no game."""
    g = player.schedule.get(str(period))
    return g["date"] if g else None
