"""P(plays): the chance a player takes the floor in a given game, the second half of the outlook (the projection
gives FP IF he plays: engine/projection.py). Expected FP for a lineup slot = P(plays) x projected FP.

Sources, by what is known before tip-off:
- News and the NBA's official report (engine/news_tags, engine/injuries): the lineup asks them first (lineup.day_outlook).
- Injury tag (ESPN, recorded pre-lock from Dec 18 2026 on): STATUS_PRIOR; scripts/fit_availability.py prints what the
  recorded days show. ACTIVE has no flat prior: it reads the streak table below. A tag is about the day it was read: OUT
  stays 0 until the return date (ESPN's expectedReturnDate, else DEFAULT_OUT_DAYS), then the player counts as active again
  (the projection's return ramp scales his first games back). Day-to-day / doubtful touch only the tag's own day.
- No tag (every day before the recorder, and future days past a tag's reach): the absence-streak table, measured on
  past seasons' box scores: P(plays next team game | straight team games missed, FP/G tier). Stable across four
  seasons (missed the last game: ~0.5; 3-5 missed: ~0.2; 11+: ~0.03).
- With the absence curve (`StreakTable.fit(curve=True)`; not in the live plans yet): the return date is the EARLIEST one. OUT
  is still 0 before it; from it on, P(plays the j-th team game | games missed by then), from the same box scores.
"""
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import fmean

from engine.history import History, View

STATUS_PRIOR = {"ACTIVE": 0.97, "DAY_TO_DAY": 0.6, "QUESTIONABLE": 0.6, "DOUBTFUL": 0.2, "OUT": 0.0,
                "SUSPENSION": 0.0, "INJURY_RESERVE": 0.0}
PRIOR_VERIFIED = False         # flip only when enough recorded days support the numbers (scripts/fit_availability.py)
DEFAULT_OUT_DAYS = 7           # an OUT tag with no return date: assume a week
STREAK_BUCKETS = (0, 1, 2, 3, 6, 11)       # lower edges: 0, 1, 2, 3-5, 6-10, 11+
TIERS = (15.0,)                # FP/G tier edges: below 15 (fringe: DNP-CDs) vs 15+ (fantasy-relevant)
MIN_SEASON_GAMES = 3           # streak table: a player counts once he has played this many games for the team
ABSENCE_BUCKETS = (0, 1, 2, 3, 6, 11, 21)  # absence curve: lower edges of the games missed so far
AHEAD = 30                     # ... measured this many team games ahead, the last point standing for the ones after
MIN_CELL = 60                  # a rate measured on fewer games isn't used: the older, coarser value stays


def _bucket(k: int) -> int:
    return max(b for b in STREAK_BUCKETS if k >= b)


def _absence_bucket(k: int) -> int:
    return max(b for b in ABSENCE_BUCKETS if k >= b)


def _tier(fpg: float) -> int:
    return sum(fpg >= t for t in TIERS)


@dataclass(frozen=True, slots=True)
class Avail:
    p: float
    source: str                # "tag:OUT", "tag:DAY_TO_DAY", "streak 0", "streak 3+", ...
    verified: bool


@dataclass
class StreakTable:
    """P(plays next team game) by absence streak and FP/G tier, counted on box scores of `seasons`; and how long absences
    run (`ahead`): P(plays the j-th team game from now) by games missed so far and tier, on the same games. A player's
    games after he changed teams are left out of the curve. An empty `ahead` = no curve: every rule that reads it falls
    back to the next-game rate and to "back on the return date"."""
    rates: dict[tuple[int, int], float] = field(default_factory=dict)
    counts: dict[tuple[int, int], int] = field(default_factory=dict)
    seasons: tuple[int, ...] = ()
    ahead: dict[tuple[int, int, int], float] = field(default_factory=dict)      # (games missed, tier, j) -> rate
    ahead_n: dict[tuple[int, int, int], int] = field(default_factory=dict)

    @classmethod
    def fit(cls, hist: History, seasons: tuple[int, ...], curve: bool = False, min_n: int = MIN_CELL) -> "StreakTable":
        acc: dict[tuple[int, int], list[int]] = {}
        far: dict[tuple[int, int, int], list[int]] = {}
        for (season, team), sched in hist.team_sched.items():
            if season not in seasons:
                continue
            sched = [tg for tg in sched if tg.final]
            left = _left_team(hist, season, team, sched) if curve else {}
            on: dict[int, set[int]] = {}                          # player -> the team games he played, by position
            for i, tg in enumerate(sched if curve else ()):
                for g in hist.by_game.get(tg.game_id, ()):
                    if g.team == team and g.played:
                        on.setdefault(g.player_id, set()).add(i)
            attached: dict[int, tuple[int, list[float]]] = {}     # player -> (streak, FP of games played)
            for i, tg in enumerate(sched):
                rows = {g.player_id: g for g in hist.by_game.get(tg.game_id, ()) if g.team == team}
                for pid, (k, fps) in attached.items():
                    if len(fps) >= MIN_SEASON_GAMES:
                        tier = _tier(fmean(fps))
                        a = acc.setdefault((_bucket(k), tier), [0, 0])
                        a[0] += pid in rows and rows[pid].played
                        a[1] += 1
                        his, m = on.get(pid, set()), _absence_bucket(k)
                        for j in range(i, min(i + AHEAD, left.get(pid, len(sched))) if curve else i):
                            c = far.setdefault((m, tier, j - i + 1), [0, 0])
                            c[0] += j in his
                            c[1] += 1
                for pid in set(attached) | set(rows):
                    k, fps = attached.get(pid, (0, []))
                    g = rows.get(pid)
                    attached[pid] = (0, fps + [g.fp]) if g and g.played else (k + 1, fps)
        return cls({k: a[0] / a[1] for k, a in acc.items() if a[1]}, {k: a[1] for k, a in acc.items()},
                   tuple(seasons), {k: a[0] / a[1] for k, a in far.items() if a[1] >= min_n},
                   {k: a[1] for k, a in far.items()})

    def plain(self) -> "StreakTable":
        """The same table without the absence curve."""
        return StreakTable(self.rates, self.counts, self.seasons)

    def rate(self, streak: int, fpg: float) -> float:
        key = (_bucket(streak), _tier(fpg))
        if key in self.rates:
            return self.rates[key]
        return STATUS_PRIOR["ACTIVE"] if streak == 0 else 0.5 ** min(streak, 5)    # empty table (tests, day one)

    def back(self, missed: int, fpg: float, ahead: int) -> float:
        """P(plays the `ahead`-th team game from now | `missed` straight games missed so far)."""
        m, tier = _absence_bucket(missed), _tier(fpg)
        for j in range(min(ahead, AHEAD), 0, -1):
            if (m, tier, j) in self.ahead:
                return self.ahead[(m, tier, j)]
        return self.rate(missed, fpg)

    def games_lost(self, missed: int, fpg: float, games: int) -> float:
        """Of the next `games` team games, how many the absence is expected to cost him: what the curve takes off a
        player who isn't hurt."""
        return sum(max(0.0, 1 - self.back(missed, fpg, j) / self.back(0, fpg, j)) for j in range(1, games + 1))


def _left_team(hist: History, season: int, team: int, sched: list) -> dict[int, int]:
    """{player: position in `sched` of the first team game after he appeared for another team}, for those who left."""
    days, out = [tg.date for tg in sched], {}
    for pid in {g.player_id for tg in sched for g in hist.by_game.get(tg.game_id, ()) if g.team == team}:
        mine = [g for g in hist.by_player.get(pid, ()) if g.season == season]
        first = min(g.date for g in mine if g.team == team)
        gone = min((g.date for g in mine if g.team != team and g.date > first), default=None)
        if gone:
            out[pid] = bisect_left(days, gone)
    return out


def absence_streak(view: View, player_id: int, season: int, team: int) -> tuple[int, float]:
    """(straight team games he missed up to the cut-off, his FP/G this season). Counts the team's final games after
    his last game played for `team`; 0 when he played the team's last game."""
    gs = view.games(player_id, season)
    if not gs:      # no game this season: every team game so far was missed (0 on opening day); last season's FP/G
        prev = view.games(player_id, season - 1)
        missed = sum(1 for tg in view.team_games(season, team) if tg.final)
        return missed, fmean(g.fp for g in prev) if prev else 0.0
    last = max((g for g in gs if g.team == team), key=lambda g: (g.date, g.tip), default=None)
    fpg = fmean(g.fp for g in gs)
    if last is None:                                         # traded here, no game for the new team yet
        return 0, fpg
    streak = sum(1 for tg in view.team_games(season, team) if tg.final and (tg.date, tg.tip) > (last.date, last.tip))
    return streak, fpg


def p_plays(table: StreakTable, streak: int, fpg: float, status: str | None = None,
            game_date: str | None = None, tag_date: str | None = None, expected_return: str | None = None,
            recently_tagged: bool = False, upcoming: tuple[str, ...] = ()) -> Avail:
    """P(plays) for one game. `status` = injury tag read on `tag_date` (None: no tag known -> streak table).
    ACTIVE (no injury) reads the measured streak table too: the tag says nothing about coach's decisions, and deep-
    bench players sit often (Dec 18: 74% of ACTIVE players with a game played). A player just cleared from an injury
    tag (`recently_tagged`) counts as streak 0: his absence is over.
    For a game after the tag's day, `upcoming` = his team's game days from the stats cut-off up to this game: OUT is 0
    until `expected_return`, the EARLIEST date, then the absence curve goes on from the games he will have missed by
    then; with no date the curve starts tomorrow. Other tags are about their own day only. Without a curve (or
    `upcoming`): OUT holds until the date (default tag day + DEFAULT_OUT_DAYS), then he counts as back (streak 0)."""
    back_rate = table.rate(0, fpg)
    curve = bool(table.ahead and upcoming)
    if status and status != "ACTIVE":
        same_day = not game_date or not tag_date or game_date == tag_date
        if status in ("OUT", "SUSPENSION", "INJURY_RESERVE"):
            if curve and not same_day:
                later = [d for d in upcoming if d > tag_date]
                if expected_return and game_date < expected_return:
                    return Avail(0.0, f"tag:{status} until {expected_return}", True)
                sits = sum(1 for d in later if expected_return and d < expected_return)
                missed = max(1, streak + len(upcoming) - len(later) + sits)
                return Avail(table.back(missed, fpg, len(later) - sits),
                             f"back from {status}: {missed} missed, game {len(later) - sits}"
                             + (f" since {expected_return}" if expected_return else " from now"), True)
            back = expected_return or (
                (date.fromisoformat(tag_date) + timedelta(days=DEFAULT_OUT_DAYS)).isoformat() if tag_date else None)
            if same_day or not back or game_date < back:
                return Avail(0.0, f"tag:{status}" + (f" until {back}" if back else ""), PRIOR_VERIFIED)
            return Avail(back_rate, f"back from {status} ({back})", PRIOR_VERIFIED)
        if same_day:
            return Avail(STATUS_PRIOR.get(status, STATUS_PRIOR["DAY_TO_DAY"]), f"tag:{status}", PRIOR_VERIFIED)
        return Avail(back_rate, f"tag:{status} (other day)", PRIOR_VERIFIED)
    k = 0 if recently_tagged else streak
    b = _bucket(k)
    label = (f"streak {b}" if b < 3 else f"streak {b}+") + (" (cleared)" if recently_tagged and streak else "")
    p = table.back(k, fpg, len(upcoming)) if curve and k and len(upcoming) > 1 else table.rate(k, fpg)
    return Avail(p, ("tag:ACTIVE, " if status else "") + label, True)


def recently_tagged(hist: History, season: int, period: int, back: int = 14) -> set[int]:
    """Players carrying an injury tag (anything but ACTIVE) in a recorded pre-lock of the `back` periods before
    `period`: if ACTIVE now, they were just cleared."""
    out: set[int] = set()
    for p in range(max(1, period - back), period):
        out |= {pid for pid, tag in hist.status.get((season, p), {}).items() if tag and tag != "ACTIVE"}
    return out
