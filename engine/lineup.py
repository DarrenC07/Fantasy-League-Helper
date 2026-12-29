"""Daily lineup optimizer on the engine's outlook (phase D of the engine rebuild). Read-only: proposes, never sets.

For the decision window's day, every active-roster player with a game gets an outlook: P(plays) (engine/availability)
x projected FP if he plays (engine/projection) = expected FP. The lineup is the max-weight assignment of players to
the league's starting slots (from ESPN at run time), under daily locks: a player whose game has tipped keeps his
slot. ESPN has no games-played cap in this league type, so each day stands alone and the daily maximum is the
weekly maximum.

Close calls go to the steadier floor (the weekly top-N bonus rewards a reliable total): each player's utility is
expected FP + `floor_w` x P(plays) x his own floor (his 10th-percentile game this season, shifted to the projection).
The projection's learned range is pooled across players (it scales with the projection only), so it can't tell a
steady player from a streaky one at the same projection; the player's own spread can.

`day_outlook()` is shared by the live plan and the replay (engine/replay.py), so both see the same numbers.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import fmean

import numpy as np
from scipy.optimize import linear_sum_assignment

from engine.availability import Avail, StreakTable, _tier, absence_streak, p_plays
from engine.backtest import Model, Pred
from engine.history import History, Target, TeamGame, View, week_of
from engine.injuries import DayTags, play_rate
from engine.news_tags import NEWS_RATE, SITS

KEEP_BONUS = 1e-3          # tie-break: keep a player in his current slot (no pointless shuffles)
FILL_BONUS = 1e-6          # a player with a game (even projected at 0) beats an empty slot
FLOOR_W = 0.1              # weight of the floor term: close calls only (replay: no FP cost, +0.05 [-0.07, +0.17])
FLOOR_Q = 0.10             # own floor = this quantile of his season games


@dataclass(frozen=True, slots=True)
class Outlook:
    """One player's game on one day, as the engine sees it before tip-off."""
    player_id: int
    game: TeamGame | None
    avail: Avail | None
    pred: Pred | None
    floor: float | None        # his own 10th-percentile game, shifted to the projection

    @property
    def fp(self) -> float:
        return self.pred.fp if self.pred else 0.0

    @property
    def p(self) -> float:
        return self.avail.p if self.avail and self.game else 0.0

    @property
    def ev(self) -> float:
        return self.p * self.fp


@dataclass(frozen=True, slots=True)
class Cand:
    player_id: int
    name: str
    eligible: frozenset            # starting-slot names he can fill ("PG", "G", "UT", ...)
    ev: float                      # expected FP today (0: no game)
    floor: float = 0.0             # P(plays) x own floor (for close calls)
    current_slot: str = "BE"
    locked: bool = False           # his game has tipped: the slot is fixed
    has_game: bool = True

    def utility(self, floor_w: float) -> float:
        return self.ev + floor_w * self.floor if self.has_game else 0.0


@dataclass
class Lineup:
    starters: dict[int, str] = field(default_factory=dict)    # player id -> slot
    ev: float = 0.0
    bench_with_games: list[int] = field(default_factory=list)


def optimize(cands: list[Cand], slots: list[str] | tuple[str, ...], floor_w: float = FLOOR_W) -> Lineup:
    """Max-utility assignment of players to starting slots. Locked players keep their slot (or bench)."""
    slots = list(slots)
    starting = set(slots)
    out = Lineup()
    for c in cands:
        if c.locked and c.current_slot in slots:
            out.starters[c.player_id] = c.current_slot
            slots.remove(c.current_slot)
    free = [c for c in cands if not c.locked and (c.has_game or c.current_slot in starting)]
    if free and slots:
        cost = np.zeros((len(free), len(slots)))
        for i, c in enumerate(free):
            u = c.utility(floor_w)
            for j, s in enumerate(slots):
                if s in c.eligible:     # a player with a game always beats an empty slot (FILL_BONUS)
                    cost[i, j] = -(max(u, 0.0) + (FILL_BONUS if c.has_game else 0.0)
                                   + (KEEP_BONUS if s == c.current_slot else 0.0))
        rows, cols = linear_sum_assignment(cost)
        for i, j in zip(rows, cols):
            if cost[i, j] < 0:
                out.starters[free[i].player_id] = slots[j]
    by = {c.player_id: c for c in cands}
    out.ev = sum(by[p].ev for p in out.starters)
    out.bench_with_games = sorted((c.player_id for c in cands if c.has_game and c.ev > 0 and not c.locked
                                   and c.player_id not in out.starters), key=lambda p: -by[p].ev)
    return out


def own_floor(view: View, player_id: int, season: int, fp: float) -> float | None:
    xs = [g.fp for g in view.games(player_id, season)]
    if len(xs) < 5:
        return None
    return float(np.quantile(np.asarray(xs), FLOOR_Q)) - fmean(xs) + fp


def team_on(view: View, hist: History, player_id: int, season: int, day: str) -> int | None:
    """His NBA team on `day`: the latest team he appeared for (DNPs included) up to the cut-off; before his first
    game of the season, his last team of the previous season."""
    gs = view.games(player_id, season, played_only=False) or view.games(player_id, season - 1, played_only=False)
    return gs[-1].team if gs else None


def fallback_pred(view: View, player_id: int, season: int) -> Pred | None:
    """No game this season yet (opening days, a long absence): his previous season's FP and minutes per game."""
    prev = view.games(player_id, season - 1)
    if len(prev) < 5:
        return None
    return Pred(fmean(g.fp for g in prev), fmean(g.minutes for g in prev))


def game_on(hist: History, season: int, team: int | None, day: str) -> TeamGame | None:
    if team is None:
        return None
    for tg in hist.team_sched.get((season, team), ()):
        if tg.date == day:
            return tg
    return None


def known_team_out(view: View, hist: History, season: int, team: int) -> tuple[int, ...]:
    """Teammates absent from the team's last game before the cut-off (an absence already running): known before
    tip-off, unlike who sits tonight."""
    past = [tg for tg in view.team_games(season, team) if tg.final]
    if not past:
        return ()
    last = past[-1]
    return hist.team_out(season, team, last.game_id, last.date)


def day_outlook(hist: History, view: View, model: Model, table: StreakTable, player_ids, season: int, day: str,
                period: int | None, tags: dict | None = None, returns: dict | None = None,
                teams: dict | None = None, tag_date: str | None = None,
                cleared: set | None = None, team_out: bool = True,
                news: dict[int, str] | None = None) -> dict[int, Outlook]:
    """Outlook of each player's game on `day`, from stats through `view.through`. `tags` = injury tag per player
    read on `tag_date` (default `day`); `returns` = expected return dates; `teams` = known NBA team per player
    (live roster), else the last team he appeared for; `cleared` = players just cleared from an injury tag; `news` =
    every NBA player's news tag for his game on `day` (engine/news_tags.day_tags): it sets P(plays) ahead of the injury tag,
    and says which teammates sit tonight or are back. Tags that also read the official report (engine/injuries.DayTags) come
    with the measured rates, and with the teams whose list is in: who isn't on it has nothing reported."""
    tags, returns, teams, cleared = tags or {}, returns or {}, teams or {}, cleared or set()
    news = news if news is not None else {}
    filed = news.filed if isinstance(news, DayTags) else set()                  # teams whose official list is in ...
    filed_before = news.filed_before if isinstance(news, DayTags) else set()    # ... or was, for a game before this one
    sits_for: dict[int | None, set[int]] = {}
    for q, tag in news.items():
        if tag in SITS:
            sits_for.setdefault(teams.get(q) or team_on(view, hist, q, season, day), set()).add(q)
    tag_date = tag_date or day
    out: dict[int, Outlook] = {}
    tm_out: dict[int, tuple[int, ...]] = {}
    upcoming: dict[int, tuple[str, ...]] = {}       # team -> its game days from the cut-off through `day`
    for pid in player_ids:
        team = teams.get(pid) or team_on(view, hist, pid, season, day)
        tg = game_on(hist, season, team, day)
        if tg is None:
            out[pid] = Outlook(pid, None, None, None, None)
            continue
        if team not in tm_out:
            tm_out[team] = tuple(sorted(
                {q for q in known_team_out(view, hist, season, team) if q not in news and team not in filed
                 and tags.get(q) in (None, "OUT", "SUSPENSION", "INJURY_RESERVE", "DOUBTFUL")}
                | sits_for.get(team, set()))) if team_out else ()
        streak, fpg = absence_streak(view, pid, season, team)
        if team not in upcoming:
            upcoming[team] = tuple(x.date for x in hist.team_sched.get((season, team), ()) if view.through < x.date <= day)
        tier = _tier(fpg)
        if (tag := news.get(pid) or ("UNLISTED" if team in filed else None)) in NEWS_RATE or tag == "UNLISTED":
            measured = isinstance(news, DayTags)
            av = Avail(play_rate(tag, tier, streak) if measured else NEWS_RATE[tag],
                       f"{'report' if measured else 'news'}:{tag}", True)
        elif tag == "MISSING" and table.ahead:                      # out tonight: the absence goes on from there
            av = p_plays(table, streak, fpg, "OUT", day, tag_date, returns.get(pid), upcoming=upcoming[team])
        elif tag == "MISSING":
            av = Avail(table.rate(streak + 1, fpg), "news:MISSING", True)
        elif tag == "BACK" or (streak and tier and team in filed_before):      # he plays, or was left off, before this one
            av = Avail(table.rate(0, fpg), "news:BACK", True)
        else:
            av = p_plays(table, streak, fpg, tags.get(pid), day, tag_date, returns.get(pid), pid in cleared,
                         upcoming[team])
        t = Target(pid, tg.game_id, season, day, period, week_of(day), team, tg.opp, tg.home,
                   tags.get(pid), tuple(q for q in tm_out[team] if q != pid),
                   "news" if (news or filed) and day == tag_date else "ongoing_at_cutoff")
        pred = (model.predict(view, t) if view.games(pid, season) else None) or fallback_pred(view, pid, season)
        out[pid] = Outlook(pid, tg, av, pred, own_floor(view, pid, season, pred.fp) if pred else None)
    return out


def cands_from(outlooks: dict[int, Outlook], eligible: dict[int, frozenset], current: dict[int, str] | None = None,
               names: dict[int, str] | None = None, locked: set | None = None) -> list[Cand]:
    current, names, locked = current or {}, names or {}, locked or set()
    out = []
    for pid, o in outlooks.items():
        fl = o.p * o.floor if o.floor is not None else o.ev
        out.append(Cand(pid, names.get(pid, str(pid)), eligible.get(pid, frozenset()), o.ev, fl,
                        current.get(pid, "BE"), pid in locked, o.game is not None))
    return out


# ---------------- the live plan ----------------

@dataclass
class LineupPlan:
    """The engine's lineup for the decision window's day, and what changes from ESPN's current lineup."""
    target_period: int
    day: str
    stats_through: str
    closes_at: datetime | None
    cands: list[Cand]
    outlooks: dict[int, Outlook]
    best: Lineup
    current_ev: float
    moves: list[tuple[str, str, str, float]]       # (player, from slot, to slot, expected FP)
    tips: dict[int, datetime | None]
    unverified_tags: list[str]                     # players whose P(plays) comes from an unverified tag prior

    def proposal(self):
        from core.proposal import Proposal
        if not self.moves:
            return None
        names = {c.player_id: c.name for c in self.cands}
        moved = {n for n, *_ in self.moves}
        tips = [t for pid, t in self.tips.items() if t and names.get(pid) in moved]
        starts = [m[0] for m in self.moves if m[2] != "BE" and m[1] in ("BE", "")]
        sits = [m[0] for m in self.moves if m[2] == "BE"]
        shifts = [f"{m[0]} {m[1]}->{m[2]}" for m in self.moves if m[2] != "BE" and m[1] not in ("BE", "")]
        parts = ([f"start {', '.join(starts)}"] if starts else []) + ([f"bench {', '.join(sits)}"] if sits else []) \
            + ([f"move {', '.join(shifts)}"] if shifts else [])
        gain = self.best.ev - self.current_ev
        return Proposal(
            kind="lineup",
            move={"period": self.target_period, "changes": sorted([m[0], m[1], m[2]] for m in self.moves)},
            title=f"Lineup for period {self.target_period} ({self.day}): " + "; ".join(parts),
            why=f"Engine lineup (expected FP = P(plays) x projection, stats through {self.stats_through}): "
                f"{self.current_ev:.1f} -> {self.best.ev:.1f} FP.",
            week_fp=round(gain, 1), ros_fp=None,
            give_up=(f"Benches {', '.join(sits)}." if sits else "Nothing."),
            closes_at=min(tips) if tips else self.closes_at,
            how="Lineup change on ESPN. Each player can move until his own tip; do all of them before the "
                "earliest tip listed.",
            checks=([f"P(plays) from unverified tag priors: {', '.join(self.unverified_tags)}"]
                    if self.unverified_tags else []))


def final_day(period_day: dict[int, str], final_through: int, day: str) -> str:
    """The last day whose stats a decision about `day` may use: the latest game day up to period `final_through`
    (days without games have no period in the store), never `day` itself."""
    before = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    return min(before, max((d for p, d in period_day.items() if p <= final_through), default=before))


@dataclass
class LiveState:
    """What `day_outlook` reads about players as ESPN shows them now: tags, NBA teams, the latest recorded return dates, and
    the stats up to the cut-off."""
    hist: History
    season: int
    day: str                                # the first day to be decided
    days: dict[int, str]                    # period -> date
    view: View
    tags: dict[int, str]
    returns: dict[int, str]
    teams: dict[int, int]
    cleared: set[int]
    tag_date: str | None                    # the day ESPN's tags are about: its current scoring period

    @classmethod
    def load(cls, con, hist: History, league, players: list, period: int, final_through: int) -> "LiveState":
        """`period` = the first day to be decided; `final_through` = the last period whose stats are final."""
        season = max(hist.seasons)
        days = dict(con.execute("SELECT period, date FROM periods WHERE season = ?", (season,)).fetchall())
        returns = {}
        snap = con.execute("SELECT snap_id FROM snapshots WHERE season = ? AND kind IN ('pre_lock', 'post_final') "
                           "ORDER BY taken_at DESC LIMIT 1", (season,)).fetchone()
        if snap:
            returns = {r[0]: r[1][:10] for r in con.execute(
                "SELECT player_id, expected_return FROM player_status WHERE snap_id = ? AND expected_return IS NOT NULL",
                (snap[0],))}
        tags = {p.playerId: (p.injuryStatus or "ACTIVE") for p in players}
        since = (datetime.fromisoformat(days[period]) - timedelta(days=14)).isoformat()
        hurt = {r[0] for r in con.execute("SELECT DISTINCT player_id FROM status_events WHERE at >= ? AND new_status "
                                          "IS NOT NULL AND new_status NOT IN ('ACTIVE', '')", (since,))}
        return cls(hist, season, days[period], days, hist.view(final_day(days, final_through, days[period])), tags, returns,
                   {p.playerId: t for p in players if (t := _pro_team_id(p))},
                   {pid for pid, tag in tags.items() if tag == "ACTIVE" and pid in hurt}, days.get(league.scoringPeriodId))

    def outlooks(self, model: Model, table: StreakTable, period: int, news: dict[int, str] | None = None,
                 returns: dict[int, str] | None = None) -> dict[int, Outlook]:
        """`news` = the reported statuses for that day's games; `returns` = return dates to go by where ESPN gives none."""
        day = self.days[period]
        return day_outlook(self.hist, self.view, model, table, list(self.tags), self.season, day, period, self.tags,
                           {**(returns or {}), **self.returns}, self.teams, self.tag_date or day, self.cleared, news=news)


def plan_live(con, league, team, win, now: datetime, hist: History | None = None, model: Model | None = None,
              table: StreakTable | None = None, floor_w: float = FLOOR_W, news: dict[int, str] | None = None) -> LineupPlan:
    """The engine's lineup for `win.target_period` (core.timing.decision_window), from the store's history (stats
    through `win.stats_final_through`), ESPN's live roster (slots, eligibility, tags) and the latest recorded
    return dates. `news` = the reported statuses for that day's games (see `day_outlook`). Nothing is written to ESPN."""
    from core.league_settings import current
    from core.schedule import game_start
    from engine.projection import Projection

    hist = hist or History.load(con, current().scoring)
    active = [p for p in team.roster if p.lineupSlot != "IR"]
    st = LiveState.load(con, hist, league, active, win.target_period, win.stats_final_through)
    day, view = st.day, st.view
    model = model or warm(Projection(), hist, view.through)
    table = table or StreakTable.fit(hist, tuple(s for s in hist.seasons if s < st.season))
    today = league.scoringPeriodId
    outlooks = st.outlooks(model, table, win.target_period, news)
    slots = list(current().starter_slots)
    starting = set(slots)
    tips = {p.playerId: game_start(p, win.target_period) for p in active}
    locked = {pid for pid, t in tips.items() if t and t <= now and win.target_period == today}
    cands = cands_from(outlooks, {p.playerId: frozenset(s for s in p.eligibleSlots if s in starting) for p in active},
                       {p.playerId: p.lineupSlot for p in active}, {p.playerId: p.name for p in active}, locked)
    best = optimize(cands, slots, floor_w)
    cur_ev = sum(c.ev for c in cands if c.current_slot in starting)
    moves = []
    for c in cands:
        if c.locked:
            continue
        to = best.starters.get(c.player_id, "BE")
        frm = c.current_slot if c.current_slot in starting else "BE"
        if to != frm:
            moves.append((c.name, c.current_slot, to, round(c.ev, 1)))
    moves.sort(key=lambda m: (m[2] == "BE", -m[3]))
    unver = [c.name for c in cands if c.has_game and outlooks[c.player_id].avail
             and not outlooks[c.player_id].avail.verified and outlooks[c.player_id].avail.p < 0.97]
    return LineupPlan(win.target_period, day, view.through, win.closes_at, cands, outlooks, best, cur_ev, moves,
                      tips, unver)


def _pro_team_id(player) -> int | None:
    from espn_api.basketball.constant import PRO_TEAM_MAP
    rev = {v: k for k, v in PRO_TEAM_MAP.items()}
    return rev.get(getattr(player, "proTeam", None))


def warm(model: Model, hist: History, through: str, weeks: int = 4) -> Model:
    """Walk the projection over the last `weeks` complete weeks before `through` (predict, then learn from the
    outcomes), so its range is calibrated the way the backtest's was. Returns the model."""
    from engine import backtest as bt
    season = max(hist.seasons)
    end = date.fromisoformat(through)
    mondays = sorted({week_of(d) for d in ((end - timedelta(days=7 * k)).isoformat() for k in range(1, weeks + 1))})
    walk = [(season, w) for w in mondays if w >= f"{season - 1}-10-01"]
    bt.run(hist, [model], [], "next_day", warmup=walk)
    model.fit(hist.view(through), [(t, a) for t, a in hist.outcomes(season) if t.date <= through])
    return model
