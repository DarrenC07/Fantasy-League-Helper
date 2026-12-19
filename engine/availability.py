"""P(plays): the chance a player takes the floor in a given game, the second half of the outlook (the projection
gives FP IF he plays: engine/projection.py). Expected FP for a lineup slot = P(plays) x projected FP.

Two sources, by what is known before tip-off:
- Injury tag (ESPN, recorded pre-lock from Dec 18 2026 on): STATUS_PRIOR for injury tags. These are the brief's
  starting priors and are UNVERIFIED (flagged on every result) until recorded tags cover enough game days to
  measure them (`tag_check()` reports what the recorded days show so far). ACTIVE is not given a flat prior: it
  reads the streak table below (measured; the first recorded day showed the flat 0.97 too high for deep-bench
  players). A tag is about the day it was read: OUT stays 0 until
  the return date (ESPN's expectedReturnDate, else DEFAULT_OUT_DAYS), then the player counts as active again (the
  projection's return ramp scales his first games back). Day-to-day / doubtful touch only the tag's own day.
- No tag (every day before the recorder, and future days past a tag's reach): the absence-streak table, measured on
  past seasons' box scores: P(plays next team game | straight team games missed, FP/G tier). Stable across four
  seasons (missed the last game: ~0.5; 3-5 missed: ~0.2; 11+: ~0.03).
"""
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import fmean

from engine.history import History, View

STATUS_PRIOR = {"ACTIVE": 0.97, "DAY_TO_DAY": 0.6, "QUESTIONABLE": 0.6, "DOUBTFUL": 0.2, "OUT": 0.0,
                "SUSPENSION": 0.0, "INJURY_RESERVE": 0.0}
PRIOR_VERIFIED = False         # flip only when tag_check() over enough recorded days supports the numbers
DEFAULT_OUT_DAYS = 7           # an OUT tag with no return date: assume a week
STREAK_BUCKETS = (0, 1, 2, 3, 6, 11)       # lower edges: 0, 1, 2, 3-5, 6-10, 11+
TIERS = (15.0,)                # FP/G tier edges: below 15 (fringe: DNP-CDs) vs 15+ (fantasy-relevant)
MIN_SEASON_GAMES = 3           # streak table: a player counts once he has played this many games for the team


def _bucket(k: int) -> int:
    return max(b for b in STREAK_BUCKETS if k >= b)


def _tier(fpg: float) -> int:
    return sum(fpg >= t for t in TIERS)


@dataclass(frozen=True, slots=True)
class Avail:
    p: float
    source: str                # "tag:OUT", "tag:DAY_TO_DAY", "streak 0", "streak 3+", ...
    verified: bool


@dataclass
class StreakTable:
    """P(plays next team game) by absence streak and FP/G tier, counted on box scores of `seasons`."""
    rates: dict[tuple[int, int], float] = field(default_factory=dict)
    counts: dict[tuple[int, int], int] = field(default_factory=dict)
    seasons: tuple[int, ...] = ()

    @classmethod
    def fit(cls, hist: History, seasons: tuple[int, ...]) -> "StreakTable":
        acc: dict[tuple[int, int], list[int]] = {}
        for (season, team), sched in hist.team_sched.items():
            if season not in seasons:
                continue
            attached: dict[int, tuple[int, list[float]]] = {}     # player -> (streak, FP of games played)
            for tg in sched:
                if not tg.final:
                    continue
                rows = {g.player_id: g for g in hist.by_game.get(tg.game_id, ()) if g.team == team}
                for pid, (k, fps) in attached.items():
                    if len(fps) >= MIN_SEASON_GAMES:
                        a = acc.setdefault((_bucket(k), _tier(fmean(fps))), [0, 0])
                        a[0] += pid in rows and rows[pid].played
                        a[1] += 1
                for pid in set(attached) | set(rows):
                    k, fps = attached.get(pid, (0, []))
                    g = rows.get(pid)
                    attached[pid] = (0, fps + [g.fp]) if g and g.played else (k + 1, fps)
        return cls({k: a[0] / a[1] for k, a in acc.items() if a[1]}, {k: a[1] for k, a in acc.items()},
                   tuple(seasons))

    def rate(self, streak: int, fpg: float) -> float:
        key = (_bucket(streak), _tier(fpg))
        if key in self.rates:
            return self.rates[key]
        return STATUS_PRIOR["ACTIVE"] if streak == 0 else 0.5 ** min(streak, 5)    # empty table (tests, day one)

    def to_json(self) -> dict:
        return {"seasons": list(self.seasons),
                "rates": [[b, t, round(r, 4), self.counts.get((b, t), 0)] for (b, t), r in sorted(self.rates.items())]}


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
            recently_tagged: bool = False) -> Avail:
    """P(plays) for one game. `status` = injury tag read on `tag_date` (None: no tag known -> streak table).
    ACTIVE (no injury) reads the measured streak table too: the tag says nothing about coach's decisions, and deep-
    bench players sit often (Dec 18: 74% of ACTIVE players with a game played). A player just cleared from an injury
    tag (`recently_tagged`) counts as streak 0: his absence is over.
    For a game after the tag's day: OUT holds until `expected_return` (default tag day + DEFAULT_OUT_DAYS), then
    the player counts as back (streak 0); other tags are about their own day only."""
    back_rate = table.rate(0, fpg)
    if status and status != "ACTIVE":
        same_day = not game_date or not tag_date or game_date == tag_date
        if status in ("OUT", "SUSPENSION", "INJURY_RESERVE"):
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
    return Avail(table.rate(k, fpg), ("tag:ACTIVE, " if status else "") + label, True)


def recently_tagged(hist: History, season: int, period: int, back: int = 14) -> set[int]:
    """Players carrying an injury tag (anything but ACTIVE) in a recorded pre-lock of the `back` periods before
    `period`: if ACTIVE now, they were just cleared."""
    out: set[int] = set()
    for p in range(max(1, period - back), period):
        out |= {pid for pid, tag in hist.status.get((season, p), {}).items() if tag and tag != "ACTIVE"}
    return out


def tag_check(hist: History, table: StreakTable, season: int) -> dict:
    """What the recorded pre-lock tags show so far: for each tag, how many tagged players with a team game that day
    played, against the prior; and the Brier score of p_plays (injury-tag priors, ACTIVE via the table) vs the streak
    table alone on the same games."""
    out: dict = {"days": [], "by_tag": {}, "brier": {}}
    sq_tag, sq_streak, n = 0.0, 0.0, 0
    for (s, period), tags in sorted(hist.status.items()):
        if s != season:
            continue
        games = [tg for (ss, _), sched in hist.team_sched.items() if ss == s for tg in sched
                 if tg.period == period and tg.final]
        if not games:
            continue
        day = games[0].date
        out["days"].append(day)
        view = hist.view((date.fromisoformat(day) - timedelta(days=1)).isoformat())
        for tg in games:
            played = {g.player_id for g in hist.by_game.get(tg.game_id, ()) if g.team == tg.team and g.played}
            for pid, tag in tags.items():
                gs = view.games(pid, s)
                if not gs or gs[-1].team != tg.team:
                    continue
                streak, fpg = absence_streak(view, pid, s, tg.team)
                y = pid in played
                pt = p_plays(table, streak, fpg, tag, day, day).p
                ps = table.rate(streak, fpg)
                a = out["by_tag"].setdefault(tag or "none", {"n": 0, "played": 0, "prior": STATUS_PRIOR.get(tag)})
                a["n"] += 1
                a["played"] += y
                sq_tag += (pt - y) ** 2
                sq_streak += (ps - y) ** 2
                n += 1
    for a in out["by_tag"].values():
        a["rate"] = a["played"] / a["n"] if a["n"] else None
    out["n"] = n
    if n:
        out["brier"] = {"tags_plus_table": sq_tag / n, "streak_table": sq_streak / n}
    return out
