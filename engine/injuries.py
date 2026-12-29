"""Every pre-game injury status the engine can read, as one source: the news headlines (engine/news_tags) and the NBA's
official report (engine/official).

When both have a player, a final ruling (OUT, AVAILABLE) beats an open tag (QUESTIONABLE, DOUBTFUL, PROBABLE) whichever
came first; of two rulings the later one counts, of two open tags the report's. Oct 20 - Dec 27 2026, 45 minutes before his
tip: 70 of the 71 rulings that met an open tag were right (62 of 62 in the news, 8 of 9 in the report).

A team that has filed its list says something about the players it leaves out too: `DayTags.filed` has those teams, and
a player of theirs without a tag is UNLISTED. `play_rate` = how often a player with each status played.
"""
from datetime import date, datetime, timedelta

from engine.news_tags import NEWS_RATE, NewsTags
from engine.official import OfficialTags

FINAL = frozenset({"OUT", "AVAILABLE"})
# How bad a status is, whoever says it: reports and news use the first four, ESPN's own tag DAY_TO_DAY and the last ones.
SEVERITY = {"PROBABLE": 1, "QUESTIONABLE": 2, "DAY_TO_DAY": 2, "DOUBTFUL": 3, "OUT": 4, "SUSPENSION": 4, "INJURY_RESERVE": 4}
# (status, FP/G tier: 0 = under 15, 1 = 15+) -> share who played, read 45 minutes before the day's first tip, Oct 20 -
# Dec 27 2026 (scripts/fit_availability.py). n = 266, 106, 315, 87; PROBABLE is one rate for both tiers (n = 88: no split
# could be tested). OUT was 4 of 1,678 and stays 0; DOUBTFUL has 35 games, too few, and keeps NEWS_RATE.
RATES: dict[tuple[str, int], float] = {
    ("QUESTIONABLE", 1): 0.63, ("QUESTIONABLE", 0): 0.37, ("AVAILABLE", 1): 0.97, ("AVAILABLE", 0): 0.63,
    ("PROBABLE", 1): 0.91, ("PROBABLE", 0): 0.91}
# (tier, team games missed so far: at least) -> share who played, of the players their team's list leaves out
# (n = 5,261, 92, 2,785, 794, 467): a fringe player sits healthy, and the longer he has sat the likelier he sits again.
UNLISTED: dict[tuple[int, int], float] = {(1, 0): 0.99, (1, 1): 0.62, (0, 0): 0.80, (0, 1): 0.50, (0, 3): 0.33}


def severity(tag: str | None) -> int:
    return SEVERITY.get(tag or "", 0)


def play_rate(status: str, tier: int, streak: int) -> float:
    if status == "UNLISTED":
        return UNLISTED[tier, max(k for t, k in UNLISTED if t == tier and k <= streak)]
    return RATES.get((status, tier), NEWS_RATE[status])


class DayTags(dict):
    """{player_id: status} for one day's games, and the teams whose official list for that day is in (`filed`) or was in
    for a game between now and then (`filed_before`)."""

    def __init__(self, tags=(), filed=(), filed_before=()):
        super().__init__(tags)
        self.filed, self.filed_before = set(filed), set(filed_before)


class InjuryTags(NewsTags):
    """NewsTags with the official report read in; `returns` (stated absences) stays the news' own."""

    def __init__(self, items, official: OfficialTags):
        super().__init__(items)
        self.official = official

    @classmethod
    def load(cls, con) -> "InjuryTags":
        return cls(cls.items(con), OfficialTags.load(con))

    def _days(self) -> set[str]:
        return super()._days() | self.official.days()

    def asof(self, day: str, when: datetime) -> dict[int, str]:
        filed_at, listed = self.official.latest(day, when)
        out = dict(listed)
        for at, pid, tag in self._by_day.get(day, ()):
            if at > when:
                break
            has = out.get(pid)
            if has is None or pid not in listed:
                out[pid] = tag
            elif tag in FINAL and (has not in FINAL or at > filed_at):
                out[pid] = tag
        return out

    def tonight(self, day: str, when: datetime) -> DayTags:
        return DayTags(self.asof(day, when), self.official.submitted(day, when))

    def day_tags(self, day: str, when: datetime) -> DayTags:
        today, before = when.date(), set()
        for i in range((date.fromisoformat(day) - today).days):
            before |= self.official.submitted((today + timedelta(days=i)).isoformat(), when)
        return DayTags(super().day_tags(day, when), self.official.submitted(day, when), before)
