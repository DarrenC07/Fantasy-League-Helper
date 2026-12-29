"""Every team's projected total for the matchup being played, on the engine's outlook: our score against the opponent's and
the weekly top-N race. Read-only.

A team's total = its points so far on ESPN + the best lineup of every day left (engine/lineup: P(plays) x projected FP, the
league's slots), as if every manager set his best lineup each day. The day of the lineup reads the same statuses as the lineup
we propose, so our points for it are that lineup's; later days read what the add/drops read. A starter whose game is on
counts for the part still to be played: ESPN's score has the rest.

Rosters: today's for games that are on, the next game day's after that (engine/live.rosters), so a move made tonight counts from
tomorrow. Players on IR don't count. The totals have the older projection's shape (agents/league_watcher.WeekProjection), and
`Race.values` gives the league watch each player's worth on the same outlook.
"""
from dataclasses import dataclass, field
from datetime import datetime
from statistics import fmean

from core.league_settings import current
from core.schedule import game_start, period_date, remaining_matchup_periods
from core.timing import slate
from engine.availability import StreakTable
from engine.lineup import LiveState, Outlook, cands_from, optimize, team_on


@dataclass
class Race:
    projection: object                              # WeekProjection: every team's total, best first
    looks: dict[int, dict[int, Outlook]]            # period -> player -> his game that day (every rostered player)
    state: LiveState
    table: StreakTable
    rostered: dict[str, int]                        # name -> player id
    ids: dict[str, int] = field(default_factory=dict)       # ... of every player in the store

    def values(self, extra=()) -> dict:
        """{name: agents/league_watcher.PlayerValue} of every rostered player and of the names in `extra` the store knows:
        projected FP per game (his season average when he has no game left this matchup, or no roster), what he is expected to
        score in the rest of the matchup, and in all games left. A player who is out keeps his FP per game."""
        out = {}
        for name in [*self.rostered, *(n for n in extra if n not in self.rostered and n in self.ids)]:
            if (v := self._value(self.rostered.get(name, self.ids.get(name)))) is not None:
                out[name] = v
        return out

    def _value(self, pid: int):
        from agents.league_watcher import PlayerValue
        st, first = self.state, self.state.day
        games = [g.fp for g in st.view.games(pid, st.season)]
        looks = [day[pid] for day in self.looks.values() if pid in day]
        fp = next((o.fp for o in looks if o.pred), fmean(games) if games else None)
        if fp is None:
            return None
        team = st.teams.get(pid) or team_on(st.view, st.hist, pid, st.season, first)
        ahead = [tg.date for tg in st.hist.team_sched.get((st.season, team), ()) if tg.date >= first]
        end = st.days.get(current().final_period)
        plays = self.table.rate(0, fp)
        week = sum(o.ev for o in looks) if looks else plays * fp * sum(1 for d in ahead if d in {st.days[p] for p in self.looks})
        return PlayerValue(plays * fp * sum(1 for d in ahead if end is None or d <= end), week, fp)


def project(con, league, later, me, win, now: datetime, inj, hist, model, table) -> Race:
    """`league` as ESPN serves it now, `later` = the same with the rosters roster moves are decided on; `win` = the lineup's
    window (core.timing.decision_window); `inj` = engine/live.Injuries."""
    from agents.league_watcher import WeekProjection
    today = league.scoringPeriodId
    left = [p for p in remaining_matchup_periods(league, period_date(league, today)) if p >= win.target_period]
    left = [p for p in left if slate(league, p).tips]                                   # days with games
    playing = [today] if win.phase == "all_tipped" and today not in left else []        # only the games still on
    then = {t.team_id: t for t in later.teams}
    totals: dict[int, dict[int, tuple[float, int]]] = {t.team_id: {} for t in league.teams}
    looks: dict[int, dict[int, Outlook]] = {}
    everyone = [p for t in then.values() for p in t.roster]
    state = LiveState.load(con, hist, later, everyone, min(playing + [win.target_period]), win.stats_final_through)
    for lg, periods in ((league, [p for p in playing + left if p == today]), (later, [p for p in left if p != today])):
        if not periods:
            continue
        teams = league.teams if lg is league else list(then.values())
        st = LiveState.load(con, hist, lg, [p for t in teams for p in t.roster], periods[0], win.stats_final_through)
        for period in periods:
            day = st.days[period]
            ahead = period > win.target_period
            looks[period] = st.outlooks(model, table, period, inj.news.day_tags(day, now) if ahead else inj.tonight(day),
                                        inj.news.returns(now) if ahead else None)
            for t in teams:
                totals[t.team_id][period] = day_total([p for p in t.roster if p.lineupSlot != "IR"], looks[period], period,
                                                      now if period == today else None)

    score, pairs, opp = {}, [], None
    ours = {t.team_id: t for t in league.teams}
    for b in league.box_scores():
        home, away = ours[b.home_team.team_id], ours[b.away_team.team_id] if b.away_team else None
        score[home.team_id] = b.home_score
        if away is not None:
            score[away.team_id] = b.away_score
        pairs.append((home, away))
        if me.team_id in (home.team_id, away.team_id if away else None):
            opp = away if home.team_id == me.team_id else home
    rows = sorted(((t, score.get(t.team_id, 0.0), sum(fp for fp, _ in totals[t.team_id].values())) for t in league.teams),
                  key=lambda r: -(r[1] + r[2]))
    wk = WeekProjection(league.currentMatchupPeriod, left, {p: totals[me.team_id][p] for p in left}, rows, ours[me.team_id], opp,
                        pairs)
    return Race(wk, looks, state, table, {p.name: p.playerId for p in everyone},
                {n: i for i, n in con.execute("SELECT player_id, name FROM players")})


def day_total(players: list, looks: dict, period: int, now: datetime | None) -> tuple[float, int]:
    """(expected points still to come from one team's day, its players with a game still to tip). `now` = None: a later day,
    nothing has tipped."""
    from agents.league_watcher import remaining_share
    slots = current().starter_slots
    tips = {p.playerId: game_start(p, period) for p in players}
    locked = {pid for pid, t in tips.items() if now and t and t <= now}
    cands = cands_from({p.playerId: looks[p.playerId] for p in players},
                       {p.playerId: frozenset(s for s in p.eligibleSlots if s in slots) for p in players},
                       {p.playerId: p.lineupSlot for p in players}, locked=locked)
    starters = optimize(cands, slots).starters
    fp = sum(c.ev * (remaining_share(tips[c.player_id], now) if c.locked else 1.0) for c in cands if c.player_id in starters)
    return fp, sum(1 for c in cands if c.has_game and c.ev > 0 and not c.locked)
