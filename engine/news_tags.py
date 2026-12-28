"""Pre-game injury tags read from the stored news headlines.

ESPN serves only TODAY's injury tag, so the recorder's pre-lock snapshots start on Dec 18 2026 and miss every day the
PC slept. Its player news is served with timestamps, though, and the status headlines follow a fixed wording ("X
(ankle) has been ruled out for Friday's game"), so the tag as it stood at any past moment can be rebuilt: the latest
status headline about that day's game published by then.

`NewsTags.asof(day, when)` -> {player_id: tag} for the games of `day`, using only items published up to `when`.
Tags: OUT, DOUBTFUL, QUESTIONABLE, PROBABLE, AVAILABLE. In-game injuries ("questionable to return") and box-score recaps are
skipped. Coverage: players the news backfill follows (rostered or widely owned), so no tag means "nothing reported".

`day_tags(day, when)` adds what the same news says about days with no headline of their own:
- a stated absence ("will miss four to six weeks", "re-evaluated in two weeks") is OUT up to its far end (Oct 20 -
  Dec 6 2026: 6 of 330 games before the end were played), unless a later report on a game says he may play;
- after a game still to come: MISSING (he sits that one, nothing is said about this one: P(plays) = the absence-streak
  table one game further on) or BACK (he plays that one: a player who played his last game).
`returns(when)` = the far end of every absence still running.
"""
import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta

# Share who played, by tag 45 min before the day's first tip (rostered players, Oct 20 - Dec 6 2026; n = 175, 6, 111,
# 22, 105), rounded toward the middle where n is small.
NEWS_RATE = {"OUT": 0.0, "DOUBTFUL": 0.05, "QUESTIONABLE": 0.55, "PROBABLE": 0.95, "AVAILABLE": 0.98}
SITS = frozenset({"OUT", "DOUBTFUL", "MISSING"})
PLAYS = frozenset({"PROBABLE", "AVAILABLE"})

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY = re.compile(r"\b(" + "|".join(WEEKDAYS) + r")\b")
_BOX_SCORE = re.compile(r"\d+ (?:points|minutes|rebounds|assists)|\d+-\d+ fg")
_IN_GAME = re.compile(r"\breturn(?:ed)? to\b|\brest of\b|\bremainder\b|\bexited\b|\bsecond half\b|\blocker room\b")
# First match wins: a final ruling outranks the listing it replaces ("ruled out after being questionable").
_TAGS = tuple((tag, re.compile(p)) for tag, p in (
    ("OUT", r"\bruled out\b|\bdowngraded to out\b"),
    ("AVAILABLE", r"\bnot (?:listed )?on the injury report\b|\bisn't (?:listed )?on the injury report\b"
                  r"|\boff (?:of )?(?:the|\w+'s?) injury report\b|\bremoved from the injury report\b"),
    ("DOUBTFUL", r"\bdoubtful\b|\b(?:not|isn't) expected to play\b|\bunlikely to play\b"),
    ("QUESTIONABLE", r"\bquestionable\b|\bgame-time (?:decision|call)\b"),
    ("PROBABLE", r"\bprobable\b|\bexpected to play\b|\blikely to play\b"),
    ("OUT", r"\b(?:is|as|remains) out\b|\b(?:won't|will not) (?:play|be available)\b|\bwill (?:miss|sit|rest)\b"
            r"|\bwill remain (?:out|sidelined|on the inactive)\b|\b(?:not|isn't) available\b|\binactive\b"
            r"|\bunavailable\b|\bheld out\b"),
    ("AVAILABLE", r"\bavailable\b|\bwill (?:play|suit up)\b|\bcleared to play\b|\bis active\b|\bset to play\b"
                  r"|\b(?:will|won't) (?:be in the )?start\b|\bwill come off the bench\b"),
))

_NUM = {w: n for n, w in enumerate("one two three four five six seven eight nine ten eleven twelve".split(), 1)}
_NUM |= {"multiple": 3, "several": 3}
_N = r"(\d+|" + "|".join(_NUM) + ")"
_LENGTH = re.compile(_N + r"(?:\s*(?:-to-|-| to | or )\s*" + _N + r")?[ -](?:more |another )?(day|week|month)s?\b")
_ABSENT = re.compile(r"\bmiss\b|\bsidelined\b|\bre-?evaluated\b|\bremains? out\b|\bis out\b")
_DAYS = {"day": 1, "week": 7, "month": 30}


def _clean(headline: str) -> str:
    return headline.lower().replace("\u2019", "'")


def absence_until(headline: str, published: datetime) -> str | None:
    """The far end of a stated absence ("four to six weeks" -> six weeks after publication), None when there is none."""
    text = _clean(headline)
    if _BOX_SCORE.search(text) or not _ABSENT.search(text):
        return None
    m = _LENGTH.search(text)
    if not m:
        return None
    n = max(_NUM.get(x) or int(x) for x in m.group(1, 2) if x)
    return (published.date() + timedelta(days=n * _DAYS[m.group(3)])).isoformat()


def parse(headline: str) -> tuple[str, int | None] | None:
    """(tag, weekday 0-6 of the game it is about, None when no day is named), or None: not a pre-game status."""
    text = _clean(headline)
    if _BOX_SCORE.search(text) or _IN_GAME.search(text):
        return None
    tag = next((t for t, p in _TAGS if p.search(text)), None)
    if tag is None:
        return None
    day = _DAY.search(text)
    return tag, WEEKDAYS.index(day.group(1)) if day else None


def game_day(published: datetime, weekday: int) -> str:
    """The first such weekday on or after the day the item came out."""
    return (published.date() + timedelta(days=(weekday - published.weekday()) % 7)).isoformat()


class NewsTags:
    def __init__(self, items: Iterable[tuple[int, datetime, str]]):
        """items: (player_id, published, headline)."""
        self._by_day: dict[str, list[tuple[datetime, int, str]]] = defaultdict(list)
        self._absences: list[tuple[datetime, int, str]] = []        # (published, player, the absence's far end)
        for pid, published, headline in items:
            if until := absence_until(headline, published):
                self._absences.append((published, pid, until))
            hit = parse(headline)
            if hit and hit[1] is not None:
                self._by_day[game_day(published, hit[1])].append((published, pid, hit[0]))
        for rows in self._by_day.values():
            rows.sort(key=lambda r: r[0])
        self._absences.sort(key=lambda r: r[0])

    @classmethod
    def load(cls, con) -> "NewsTags":
        return cls(cls.items(con))

    @staticmethod
    def items(con) -> list[tuple[int, datetime, str]]:
        """The store's ESPN items: the other sources carry a date without a time, no use before a tip-off."""
        return [(r[0], datetime.fromisoformat(r[1]), r[2]) for r in con.execute(
            "SELECT player_id, published, headline FROM news WHERE source = 'ESPN' AND player_id IS NOT NULL "
            "AND published IS NOT NULL AND COALESCE(date_only, 0) = 0 AND headline IS NOT NULL")]

    def asof(self, day: str, when: datetime) -> dict[int, str]:
        """Each player's latest tag for his game on `day` among the items published by `when`."""
        return {pid: tag for at, pid, tag in self._by_day.get(day, ()) if at <= when}

    def tonight(self, day: str, when: datetime) -> dict[int, str]:
        """The tags for a lineup on `day` itself: that game's own reports, without the stated absences."""
        return self.asof(day, when)

    def returns(self, when: datetime) -> dict[int, str]:
        """{player: the far end of his stated absence} for the absences still running at `when`. A later report that
        he may play some game (anything but OUT / DOUBTFUL) ends it."""
        out: dict[int, tuple[datetime, str]] = {}
        for at, pid, until in self._absences:
            if at <= when:
                out[pid] = (at, until)
        for rows in self._by_day.values():
            for at, pid, tag in rows:
                if tag not in SITS and pid in out and out[pid][0] < at <= when:
                    del out[pid]
        return {pid: until for pid, (_, until) in out.items() if until > when.date().isoformat()}

    def _days(self) -> set[str]:
        """Every day some tag is about."""
        return set(self._by_day)

    def day_tags(self, day: str, when: datetime) -> dict[int, str]:
        """Every player's tag for his game on `day` as known at `when`: that game's own headline, else a stated
        absence that covers it, else what is known about a game between now and then (see the module doc)."""
        today, out = when.date().isoformat(), {}
        for d in sorted(d for d in self._days() if today <= d < day):
            for pid, tag in self.asof(d, when).items():
                if tag in SITS:
                    out[pid] = "MISSING"
                elif tag in PLAYS:
                    out[pid] = "BACK"
                else:
                    out.pop(pid, None)
        out |= {pid: "OUT" for pid, until in self.returns(when).items() if day < until}
        return out | self.asof(day, when)
