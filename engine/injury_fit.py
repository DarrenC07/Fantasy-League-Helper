"""Measure what the injury sources are worth: how often a player with each status played, and how an absence runs on.
Returns data; scripts/fit_availability.py prints it. The values in use are constants (engine/injuries.py), changed by hand
when a refit clears the rules it was given beforehand.

Each player's games hang together (one long injury is one story, not ten), so every interval resamples players."""
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from statistics import fmean

import numpy as np

from engine.availability import MIN_SEASON_GAMES, StreakTable, _tier, absence_streak, p_plays, recently_tagged
from engine.history import History, day_before
from engine.injuries import DayTags, InjuryTags
from engine.lineup import day_outlook
from engine.news_tags import NewsTags
from engine.official import LEAD

DRAWS = 4000


@dataclass(frozen=True, slots=True)
class Obs:
    """One player and one of his team's games, as known LEAD before the tip."""
    player_id: int
    date: str
    status: str                # UNLISTED: his team's list is in without him; NONE: no list and no news
    tier: int
    streak: int                # straight team games missed before this one
    played: bool


@dataclass(frozen=True, slots=True)
class Ahead:
    """A later game of a player who was OUT on `seen`: the `ahead`-th after it, `missed` games gone by then (that day's
    included)."""
    player_id: int
    seen: str
    date: str
    tier: int
    missed: int
    ahead: int
    days: int                  # calendar days since `seen`
    played: bool


@dataclass(frozen=True, slots=True)
class Scored:
    """One player-game with the P(plays) each contender gave it. `seen`: the day it was given."""
    player_id: int
    seen: str
    date: str
    tier: int
    played: bool
    p: dict[str, float]


@dataclass(frozen=True, slots=True)
class Rate:
    p: float
    lo: float
    hi: float
    n: int
    players: int


class EspnTags:
    """ESPN's own tag at the recorded pre-locks, in the shape `observe` reads (days without one give no status)."""

    def __init__(self, hist: History, season: int):
        self._days = {tg.date: hist.status[(season, tg.period)] for (s, _), sched in hist.team_sched.items() if s == season
                      for tg in sched if (season, tg.period) in hist.status}

    def day_tags(self, day: str, _when: datetime) -> DayTags:
        return DayTags({pid: tag for pid, tag in self._days.get(day, {}).items() if tag})


def _team_games(hist: History, season: int, until: str):
    """(team, its final games up to `until`, i, {player: (games missed, FP/G)}) before each game i, for the players whose
    last game was for this team, with enough games to have a tier."""
    last_team: dict[int, list[tuple[str, int]]] = {
        pid: [(g.date, g.team) for g in gs if g.season == season and g.played] for pid, gs in hist.by_player.items()}
    for (s, team), sched in hist.team_sched.items():
        if s != season:
            continue
        sched = [tg for tg in sched if tg.final and tg.date <= until]
        seen: dict[int, int] = {}                                   # player -> position of his last game here
        for i, tg in enumerate(sched):
            now = {}
            for pid, at in seen.items():
                before = [t for d, t in last_team[pid] if d < tg.date]
                if len(before) >= MIN_SEASON_GAMES and before[-1] == team:
                    now[pid] = i - at - 1
            yield team, sched, i, now
            for g in hist.by_game.get(tg.game_id, ()):
                if g.team == team and g.played:
                    seen[g.player_id] = i


def _fpg(hist: History, season: int) -> Callable[[int, str], float]:
    lines = {pid: [(g.date, g.fp) for g in gs if g.season == season and g.played] for pid, gs in hist.by_player.items()}
    return lambda pid, day: fmean(fp for d, fp in lines[pid] if d < day)


def _played(hist: History, tg, team: int) -> set[int]:
    return {g.player_id for g in hist.by_game.get(tg.game_id, ()) if g.team == team and g.played}


def observe(hist: History, tags: "InjuryTags | EspnTags", season: int, until: str, first_tip: bool = False) -> list[Obs]:
    """Every player-game up to `until` with his status LEAD before his own tip (or the day's first tip)."""
    fpg, out = _fpg(hist, season), []
    opens: dict[str, str] = {}
    for (s, _), sched in hist.team_sched.items():
        if s == season:
            for tg in sched:
                opens[tg.date] = min(opens.get(tg.date, tg.tip), tg.tip)
    for team, sched, i, now in _team_games(hist, season, until):
        tg = sched[i]
        when = datetime.fromisoformat(opens[tg.date] if first_tip else tg.tip) - LEAD
        known, on = tags.day_tags(tg.date, when), _played(hist, tg, team)
        none = "UNLISTED" if team in known.filed else "NONE"
        out += [Obs(pid, tg.date, known.get(pid, none), _tier(fpg(pid, tg.date)), streak, pid in on)
                for pid, streak in now.items()]
    return out


def outs_ahead(hist: History, tags: InjuryTags, season: int, until: str, games: int = 15) -> list[Ahead]:
    """The next `games` team games of every player OUT for a game, from each such game on."""
    fpg, out = _fpg(hist, season), []
    for team, sched, i, now in _team_games(hist, season, until):
        tg = sched[i]
        known = tags.asof(tg.date, datetime.fromisoformat(tg.tip) - LEAD)
        gone = [pid for pid in now if known.get(pid) == "OUT"]
        for j, later in enumerate(sched[i + 1:i + 1 + games] if gone else (), 1):
            on = _played(hist, later, team)
            wait = (datetime.fromisoformat(later.date) - datetime.fromisoformat(tg.date)).days
            out += [Ahead(pid, tg.date, later.date, _tier(fpg(pid, tg.date)), now[pid] + 1, j, wait, pid in on)
                    for pid in gone]
    return out


class _NoModel:
    def predict(self, *_):
        return None


def nights(hist: History, table: StreakTable, sources: dict[str, NewsTags], season: int, first: str, last: str,
           first_tip: bool = True) -> list[Scored]:
    """Every player-game from `first` through `last` with the P(plays) the lineup reads (lineup.day_outlook), once per source
    of tags, LEAD before the day's first tip (or his own). ESPN's recorded tag, where there is one, is there for all."""
    fpg = _fpg(hist, season)
    who: dict[str, dict[int, tuple]] = defaultdict(dict)                 # day -> player -> (his game, his team)
    for team, sched, i, now in _team_games(hist, season, last):
        if now and sched[i].date >= first:
            who[sched[i].date] |= {pid: (sched[i], team) for pid in now}
    out = []
    for day, players in sorted(who.items()):
        view, period = hist.view(day_before(day)), next(iter(players.values()))[0].period
        opens = min(tg.tip for sched in hist.team_sched.values() for tg in sched if tg.date == day)
        tips: dict[str, list[int]] = defaultdict(list)
        for pid, (tg, _) in players.items():
            tips[opens if first_tip else tg.tip].append(pid)
        for tip, pids in tips.items():
            when, teams = datetime.fromisoformat(tip) - LEAD, {pid: players[pid][1] for pid in pids}
            looks = {name: day_outlook(hist, view, _NoModel(), table, pids, season, day, period,
                                       hist.status.get((season, period), {}), teams=teams, team_out=False,
                                       cleared=recently_tagged(hist, season, period), news=src.tonight(day, when))
                     for name, src in sources.items()}
            out += [Scored(pid, day, day, _tier(fpg(pid, day)), pid in _played(hist, *players[pid]),
                           {name: look[pid].avail.p for name, look in looks.items()}) for pid in pids]
    return out


def dated_outs(con, hist: History, tables: dict[str, StreakTable], season: int, first: str, last: str) -> list[Scored]:
    """Players ESPN had OUT in a recorded snapshot (each day's last one) from `first` through `last`, and their later games up
    to `last`, with the P(plays) each table gives (availability.p_plays, with ESPN's return date)."""
    dates = {tg.period: tg.date for (s, _), sched in hist.team_sched.items() if s == season for tg in sched}
    snaps = {}
    for sid, kind, period in con.execute(
            "SELECT snap_id, kind, period FROM snapshots WHERE season = ? AND kind != 'backfill' ORDER BY taken_at", (season,)):
        if first <= dates.get(period, "") <= last:
            snaps[dates[period]] = (sid, kind)
    out = []
    for day, (sid, kind) in sorted(snaps.items()):
        view = hist.view(day if kind == "post_final" else day_before(day))       # after that night's games, or before them
        for pid, ret in con.execute("SELECT player_id, expected_return FROM player_status WHERE snap_id = ? AND "
                                    "injury_status IN ('OUT', 'INJURY_RESERVE', 'SUSPENSION')", (sid,)):
            played = [g for g in view.games(pid, season) if g.played]
            if len(played) < MIN_SEASON_GAMES:
                continue
            team = played[-1].team
            streak, fpg = absence_streak(view, pid, season, team)
            sched = [tg for tg in hist.team_sched[(season, team)] if tg.final and view.through < tg.date <= last]
            days = tuple(tg.date for tg in sched)
            out += [Scored(pid, day, tg.date, _tier(fpg), pid in _played(hist, tg, team),
                           {name: p_plays(t, streak, fpg, "OUT", tg.date, day, ret[:10] if ret else None,
                                          upcoming=days[:i + 1]).p for name, t in tables.items()})
                    for i, tg in enumerate(sched) if tg.date > day]
    return out


def _by_player(obs: Iterable, value: Callable[[object], float], seed: int = 5) -> Rate:
    """Mean of `value` with a 90% interval, players resampled."""
    acc: dict[int, list[float]] = defaultdict(lambda: [0.0, 0.0])
    games = set()
    for o in obs:
        acc[o.player_id][0] += value(o)
        acc[o.player_id][1] += 1
        games.add((o.player_id, o.date))
    if not acc:
        return Rate(float("nan"), float("nan"), float("nan"), 0, 0)
    tot, n = np.array(list(acc.values())).T
    w = np.random.default_rng(seed).multinomial(len(n), np.full(len(n), 1 / len(n)), DRAWS)
    lo, hi = np.quantile((w @ tot) / (w @ n), [0.05, 0.95])
    return Rate(float(tot.sum() / n.sum()), float(lo), float(hi), len(games), len(n))


def rate(obs: Iterable) -> Rate:
    """Share who played; `n` = different player-games."""
    return _by_player(obs, lambda o: float(o.played))


def brier_diff(obs: Iterable, new: Callable, old: Callable) -> Rate:
    """Brier score of `new` minus that of `old` on the same games (below 0: `new` is better)."""
    return _by_player(obs, lambda o: (new(o) - o.played) ** 2 - (old(o) - o.played) ** 2)


def curve_p(table: StreakTable, o: Ahead) -> float:
    return table.back(o.missed, _tier_fpg(o.tier), o.ahead)


def _tier_fpg(tier: int) -> float:
    """An FP/G inside the tier (StreakTable is asked by FP/G)."""
    return 30.0 if tier else 5.0
