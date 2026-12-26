"""Point-in-time history for walk-forward backtests (and, later, for live projections).

`History.load(con, scoring)` reads every regular-season / cup box score in the store once, scores it under the
league's rules, and indexes it per player, per team and per season. `History.view(through)` is a read-only window
that shows ONLY the games of days up to and including `through`: the days whose stats were final when a decision
for the next day had to be made (core.timing.decision_window: trust stats through `stats_final_through`). A model
gets nothing but a View and a Target, so it can't see the game it predicts.

What a Target carries beyond the schedule is labelled by when it is known:
- status: the injury tag at the latest pre-lock snapshot of the game's period (recorded from Dec 18 2026 on; None
  before), known before the day's first tip.
- team_out: teammates who sat this game. Historically this comes from the box score (who didn't play), standing in
  for the pre-game injury report; a late scratch leaks a little. Flagged by `team_out_source`.
Outcomes (FP, minutes, played) live apart from the Target (`Actual`), and only the harness reads them.
"""
import json
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from core.scoring import fantasy_points

SEASON_TYPES = (2, 5)          # regular season and NBA Cup games (preseason 1 and playoffs 3 are left out)
TEAMMATE_WINDOW = 10           # a teammate is "expected" if he played one of the team's last N games


@dataclass(frozen=True, slots=True)
class Game:
    """One player's line in one NBA game (DNPs included, played = minutes > 0)."""
    player_id: int
    game_id: int
    season: int
    date: str                  # ISO date of the tip (local)
    tip: str
    period: int | None
    team: int
    opp: int
    home: bool
    minutes: float
    started: bool | None
    fp: float
    line: dict = field(compare=False, hash=False, repr=False)

    @property
    def played(self) -> bool:
        return self.minutes > 0


@dataclass(frozen=True, slots=True)
class TeamGame:
    game_id: int
    season: int
    date: str
    tip: str
    period: int | None
    team: int
    opp: int
    home: bool
    final: bool


@dataclass(frozen=True, slots=True)
class Target:
    """A game to predict: what is known about it before tip-off."""
    player_id: int
    game_id: int
    season: int
    date: str
    period: int | None
    week: str                  # Monday of the matchup week (ISO date): matchup weeks run Monday to Sunday
    team: int
    opp: int
    home: bool
    status: str | None = None             # pre-lock injury tag (recorded periods only)
    team_out: tuple[int, ...] = ()         # teammates who sat (see module doc)
    team_out_source: str = "box_score"


@dataclass(frozen=True, slots=True)
class Actual:
    fp: float
    minutes: float
    played: bool


def week_of(d: str | date) -> str:
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return (d - timedelta(days=d.weekday())).isoformat()


def day_before(d: str) -> str:
    return (date.fromisoformat(d) - timedelta(days=1)).isoformat()


class History:
    def __init__(self, games: list[Game], team_games: list[TeamGame], status: dict | None = None,
                 matchup_weeks: dict | None = None, positions: dict | None = None):
        self.by_player: dict[int, list[Game]] = defaultdict(list)
        self.by_game: dict[int, list[Game]] = defaultdict(list)
        for g in sorted(games, key=lambda g: (g.date, g.tip, g.game_id)):
            self.by_player[g.player_id].append(g)
            self.by_game[g.game_id].append(g)
        self._pdates = {p: [g.date for g in gs] for p, gs in self.by_player.items()}
        self.team_sched: dict[tuple[int, int], list[TeamGame]] = defaultdict(list)
        for t in sorted(team_games, key=lambda t: (t.date, t.tip, t.game_id)):
            # Finals outside the fantasy calendar (Cup final, play-in, All-Star) have no scoring period and no box
            # scores: kept, they would read as a game every player of both teams missed.
            if t.final and t.period is None and t.game_id not in self.by_game:
                continue
            self.team_sched[(t.season, t.team)].append(t)
        self._tdates = {k: [t.date for t in v] for k, v in self.team_sched.items()}
        # League FP per minute, cumulative by date, per season.
        self._lg: dict[int, tuple[list[str], list[float], list[float]]] = {}
        per_day: dict[int, dict[str, list[float]]] = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
        for g in games:
            if g.played:
                acc = per_day[g.season][g.date]
                acc[0] += g.fp
                acc[1] += g.minutes
        for s, days in per_day.items():
            ds, fp, mins, a, b = sorted(days), [], [], 0.0, 0.0
            for d in ds:
                a += days[d][0]
                b += days[d][1]
                fp.append(a)
                mins.append(b)
            self._lg[s] = (ds, fp, mins)
        self.status = status or {}                  # (season, period) -> {player_id: tag}
        self.matchup_weeks = matchup_weeks or {}    # (season, week monday) -> matchup period number
        self.seasons = sorted({g.season for g in games})
        self.positions = positions or {}            # player_id -> ESPN default position id (1 PG .. 5 C)

    # ---------------- loading ----------------

    @classmethod
    def load(cls, con, scoring: dict[str, float], seasons: tuple[int, ...] | None = None) -> "History":
        where = "" if not seasons else f" AND p.season IN ({','.join(str(int(s)) for s in seasons)})"
        st = ",".join(str(x) for x in SEASON_TYPES)
        games = []
        for r in con.execute(
                "SELECT p.player_id, p.game_id, p.season, g.date, g.tip, g.period, p.pro_team_id, g.home_id, "
                "g.away_id, p.minutes, p.started, p.line FROM player_games p JOIN nba_games g USING(game_id) "
                f"WHERE g.season_type IN ({st}) AND g.status = 'STATUS_FINAL'{where}"):
            line = json.loads(r[11]) if r[11] else {}
            team, home_id, away_id = r[6], r[7], r[8]
            home = team == home_id
            games.append(Game(r[0], r[1], r[2], r[3], r[4] or r[3], r[5], team, away_id if home else home_id,
                              home, float(r[9] or 0), None if r[10] is None else bool(r[10]),
                              float(fantasy_points(line, scoring) or 0), line))
        tgs = []
        for r in con.execute("SELECT game_id, season, date, tip, period, home_id, away_id, status FROM nba_games "
                             f"WHERE (season_type IN ({st}) OR season_type IS NULL){where.replace('p.', '')}"):
            for team, opp, home in ((r[5], r[6], True), (r[6], r[5], False)):
                tgs.append(TeamGame(r[0], r[1], r[2], r[3] or r[2], r[4], team, opp, home,
                                    r[7] == "STATUS_FINAL"))
        status: dict = defaultdict(dict)
        for r in con.execute("SELECT s.season, s.period, p.player_id, p.injury_status FROM snapshots s "
                             "JOIN player_status p USING(snap_id) WHERE s.kind = 'pre_lock'"):
            status[(r[0], r[1])][r[2]] = r[3]
        mw = {}
        for r in con.execute("SELECT t.season, p.date, t.matchup_period FROM team_period_points t JOIN periods p "
                             "ON p.season = t.season AND p.period = t.period GROUP BY t.season, t.period"):
            mw[(r[0], week_of(r[1]))] = r[2]
        pos = {r[0]: r[1] for r in con.execute("SELECT player_id, default_pos_id FROM players") if r[1]}
        return cls(games, tgs, dict(status), mw, pos)

    # ---------------- views and targets ----------------

    def view(self, through: str) -> "View":
        return View(self, through)

    def week_label(self, season: int, week: str) -> str:
        m = self.matchup_weeks.get((season, week))
        return f"{season} wk {m}" if m else f"{season} {week}"

    def outcomes(self, season: int, played_only: bool = True) -> list[tuple[Target, Actual]]:
        """Every final game of `season` as (Target, Actual), in date order."""
        out = []
        for gid, rows in sorted(self.by_game.items(), key=lambda kv: kv[1][0].date):
            if rows[0].season != season:
                continue
            for g in rows:
                if played_only and not g.played:
                    continue
                out.append((self.target_for(g), Actual(g.fp, g.minutes, g.played)))
        out.sort(key=lambda ta: (ta[0].date, ta[0].game_id, ta[0].player_id))
        return out

    def target_for(self, g: Game) -> Target:
        tag = self.status.get((g.season, g.period), {}).get(g.player_id) if g.period else None
        return Target(g.player_id, g.game_id, g.season, g.date, g.period, week_of(g.date), g.team, g.opp, g.home,
                      tag, self.team_out(g.season, g.team, g.game_id, g.date))

    def team_out(self, season: int, team: int, game_id: int, d: str) -> tuple[int, ...]:
        """Teammates who played one of the team's previous TEAMMATE_WINDOW games (for this team) but not this one."""
        sched = self.team_sched.get((season, team), [])
        i = bisect_right(self._tdates.get((season, team), []), day_before(d))
        prev = {t.game_id for t in sched[max(0, i - TEAMMATE_WINDOW):i]}
        seen = {g.player_id for gid in prev for g in self.by_game.get(gid, ()) if g.team == team and g.played}
        here = {g.player_id for g in self.by_game.get(game_id, ()) if g.team == team and g.played}
        return tuple(sorted(seen - here))


class View:
    """History as known at the end of day `through` (inclusive). Read-only; never shows a later game."""

    def __init__(self, hist: History, through: str):
        self._h = hist
        self.through = through

    def games(self, player_id: int, season: int | None = None, played_only: bool = True) -> list[Game]:
        rows = self._h.by_player.get(player_id, [])
        rows = rows[:bisect_right(self._h._pdates.get(player_id, []), self.through)]
        if season is not None:
            rows = [g for g in rows if g.season == season]
        return [g for g in rows if g.played] if played_only else rows

    def position(self, player_id: int) -> int | None:
        """ESPN default position id (1 PG, 2 SG, 3 SF, 4 PF, 5 C); a static fact, None when unknown."""
        return self._h.positions.get(player_id)

    def team_games(self, season: int, team: int) -> list[TeamGame]:
        sched = self._h.team_sched.get((season, team), [])
        return sched[:bisect_right(self._h._tdates.get((season, team), []), self.through)]

    def before(self, d: str) -> "View":
        """An earlier view: history as known the day before `d` (never later than this one)."""
        return View(self._h, min(self.through, day_before(d)))

    def absentees(self, season: int, team: int, tg: TeamGame) -> tuple[int, ...]:
        """Who sat one of the team's past games (History.team_out); nothing for a game after the cut-off."""
        return self._h.team_out(season, team, tg.game_id, tg.date) if tg.date <= self.through else ()

    def game_players(self, game_id: int) -> list[Game]:
        rows = self._h.by_game.get(game_id, [])
        return list(rows) if rows and rows[0].date <= self.through else []

    def league_fpm(self, season: int) -> float | None:
        ds, fp, mins = self._h._lg.get(season, ([], [], []))
        i = bisect_right(ds, self.through)
        if i == 0:
            return None
        return fp[i - 1] / mins[i - 1] if mins[i - 1] else None

    def status(self, season: int, period: int) -> dict[int, str]:
        """Pre-lock tags of `period` (taken before that period's first tip): visible once the day before it ends."""
        d = self._period_date(season, period)
        return dict(self._h.status.get((season, period), {})) if d and day_before(d) <= self.through else {}

    def _period_date(self, season: int, period: int) -> str | None:
        for (s, t), sched in self._h.team_sched.items():
            if s == season:
                for tg in sched:
                    if tg.period == period:
                        return tg.date
        return None
