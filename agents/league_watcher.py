"""League watcher: standings (with the optional weekly top-N bonus point), the week's matchups and the top-N race,
other teams' adds/drops/trades, and suspicious-trade flags. Read-only.

Its output is report lines, never proposals: we can't act on other teams' moves.

Suspicious-trade flags (each one says why):
- value gap: one side gets clearly more rest-of-season FP (raw FP x games left, both sides' players);
- repeat pair: the same two teams have traded before this season;
- deadline: within DEADLINE_DAYS of the trade deadline;
- dumping: a team outside the playoff spots gives up the bigger side;
- flip: a team trades a player it picked up in the FLIP_DAYS before;
- close matchup: either team is in a matchup projected within CLOSE_MARGIN this week, and the trade
  helps one side this week while costing it rest-of-season value (win now, pay later).
Separately, any drop followed by another team adding that player within HANDOFF_HOURS is flagged
(the "drop it to a friend" pattern), unless it was us.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from agents.lineup_optimizer import NEVER_LOCKED, optimize, team_candidates
from core.league_settings import current

VALUE_GAP = 0.25          # share of the bigger side's ROS FP...
VALUE_GAP_MIN = 200.0     # ...and at least this many FP
DEADLINE_DAYS = 14
FLIP_DAYS = 3
HANDOFF_HOURS = 72        # waivers take a day, so a handoff can show up a day or two later
HANDOFF_MIN_FPG = 25.0    # only players worth rostering: fringe guys cycle through waivers all the time
CLOSE_MARGIN = 0.10       # projected margin within 10% of the bigger total
RECENT_HOURS = 48         # moves listed in the report


# ---------------- week projection + top-N cutoff ----------------

@dataclass
class WeekProjection:
    matchup: int
    periods: list[int]
    my_days: dict[int, tuple[float, int]]      # period -> (proj FP, our players with games)
    ranked: list[tuple]                          # (team, now_pts, rest) best first
    me: object
    opp: object | None
    pairs: list[tuple] = field(default_factory=list)  # (home, away) this matchup

    def total(self, team) -> float:
        for t, now_pts, rest in self.ranked:
            if t == team:
                return now_pts + rest
        return 0.0

    @property
    def my_rank(self) -> int:
        return [r[0] for r in self.ranked].index(self.me) + 1

    @property
    def cutoff_gap(self) -> float | None:
        """Margin over #(N+1) if we're in the top N, else the gap to #N (negative). None when the league
        has no weekly top-N bonus (league.toml) or too few teams."""
        n = current().top_n_bonus
        if not n or len(self.ranked) <= n:
            return None
        mine = self.total(self.me)
        other = self.ranked[n] if self.my_rank <= n else self.ranked[n - 1]
        return mine - (other[1] + other[2])

    def margin(self, team) -> tuple[object, float, float] | None:
        """(opponent, projected margin, margin as a share of the bigger total) for a team's matchup."""
        for h, a in self.pairs:
            if team in (h, a) and a is not None:
                opp = a if team == h else h
                mine, theirs = self.total(team), self.total(opp)
                return opp, mine - theirs, abs(mine - theirs) / max(mine, theirs, 1.0)
        return None


LIVE_GAME = timedelta(hours=2, minutes=15)   # tip to final buzzer, for the share of a live game still to play


def remaining_share(tip: datetime, now: datetime) -> float:
    """Share of a game still to be played: 1 at tip, 0 once it is (about) over. 0 before tip: an unstarted game
    is an unlocked candidate, counted by the optimizer."""
    if tip > now:
        return 0.0
    return max(0.0, 1.0 - (now - tip) / LIVE_GAME)


def in_progress_fp(team, cands, period: int, now: datetime) -> float:
    """Projected FP still to come from locked STARTERS whose game is in progress. ESPN's live score holds only
    what they've scored so far; without this, a team with more players mid-game looked worse than it is
    (the top-5 race swung ~165 FP in an hour on Dec 14)."""
    from core.schedule import game_start
    slots = set(current().starter_slots)
    by_name = {c.name: c for c in cands}
    total = 0.0
    for p in team.roster:
        c = by_name.get(p.name)
        tip = game_start(p, period)
        if c is None or not c.locked or tip is None or p.lineupSlot not in slots:
            continue
        total += c.value * remaining_share(tip, now)
    return total


def project_rest_of_week(team, year, periods, today, now, live_today: bool = False):
    """Projected FP still to come this matchup if the team plays its best lineup every day (today: the unlocked
    players' best lineup plus the unplayed share of the locked starters' live games). `live_today`: today isn't
    in `periods` (every game has tipped, the window targets the next day) but its games may still be running."""
    total, per_day = 0.0, {}
    if live_today and today not in periods:
        total += in_progress_fp(team, team_candidates(team, year, today, now), today, now)
    for p in periods:
        cands = team_candidates(team, year, p, now if p == today else NEVER_LOCKED)
        best = optimize(cands)
        live = in_progress_fp(team, cands, p, now) if p == today else 0.0
        per_day[p] = (best.projected + live, sum(1 for c in cands if c.value > 0 and not c.locked))
        total += best.projected + live
    return total, per_day


def week_projection(league, me, year: int, win, now: datetime) -> WeekProjection:
    """All teams' projected matchup totals (assumes every team starts its best lineup daily)."""
    from datetime import date

    from core.schedule import remaining_matchup_periods
    from core.timing import slate

    today = league.scoringPeriodId
    s_today = slate(league, today)
    anchor = s_today.first_tip.date() if s_today.tips else date.today()
    # From the league's window day, not our target day: other teams may play days we don't.
    periods = [p for p in remaining_matchup_periods(league, anchor) if p >= win.target_period]
    scores, opp, pairs = {}, None, []
    for b in league.box_scores():
        scores[b.home_team.team_id] = b.home_score
        if b.away_team:
            scores[b.away_team.team_id] = b.away_score
        pairs.append((b.home_team, b.away_team or None))
        if me in (b.home_team, b.away_team):
            opp = b.away_team if b.home_team == me else b.home_team
    rows, my_days = [], {}
    for team in league.teams:
        rest, days = project_rest_of_week(team, year, periods, today, now, live_today=win.phase == "all_tipped")
        rows.append((team, scores.get(team.team_id, 0.0), rest))
        if team == me:
            my_days = days
    rows.sort(key=lambda r: -(r[1] + r[2]))
    return WeekProjection(league.currentMatchupPeriod, periods, my_days, rows, me, opp, pairs)


# ---------------- standings: 1 point per win (+ 1 per top-N week when the bonus is on) ----------------

@dataclass
class StandingRow:
    """With a weekly top-N bonus, ESPN's W-L already counts both weekly points (checked live: 70 wins after
    7 matchups x 10 teams), so wins = league points, h2h = wins - top-N weeks."""
    team: str
    team_id: int
    wins: int
    losses: int
    ties: int
    points_for: float
    top5: int

    @property
    def league_pts(self) -> int:
        return self.wins

    @property
    def h2h_wins(self) -> int:
        return self.wins - self.top5


def weekly_scores(schedule: list[dict], before: int) -> dict[int, dict[int, float]]:
    """{matchup: {team_id: points}} for matchups before `before` (finished), from ESPN's raw schedule."""
    out: dict[int, dict[int, float]] = {}
    for m in schedule:
        mp = m.get("matchupPeriodId")
        if mp is None or mp >= before:
            continue
        for side in ("home", "away"):
            s = m.get(side)
            if s and "teamId" in s:
                out.setdefault(mp, {})[s["teamId"]] = float(s.get("totalPoints", 0.0))
    return out


def top_n_counts(weekly: dict[int, dict[int, float]], n: int | None = None) -> dict[int, int]:
    """How many weeks each team finished top n in points (a tie at the cutoff counts for everyone tied).
    n defaults to the league's weekly top-N bonus; 0 = no bonus, no counts."""
    n = current().top_n_bonus if n is None else n
    counts: dict[int, int] = {}
    if n <= 0:
        return counts
    for scores in weekly.values():
        if len(scores) <= n:
            continue
        cut = sorted(scores.values(), reverse=True)[n - 1]
        for tid, pts in scores.items():
            if pts >= cut:
                counts[tid] = counts.get(tid, 0) + 1
    return counts


def standings_table(teams, weekly: dict[int, dict[int, float]]) -> list[StandingRow]:
    top = top_n_counts(weekly)
    rows = [StandingRow(t.team_name, t.team_id, t.wins, t.losses, getattr(t, "ties", 0), t.points_for,
                        top.get(t.team_id, 0)) for t in teams]
    # Playoff tiebreak is total points.
    return sorted(rows, key=lambda r: (-r.wins, -r.points_for))


# ---------------- activity ----------------

ACTION = {178: "FA ADDED", 180: "WAIVER ADDED", 179: "DROPPED", 181: "DROPPED", 239: "DROPPED", 244: "TRADED"}


@dataclass
class Tx:
    when: datetime
    team: str            # team making the move (TRADED: the team sending the player)
    action: str          # FA ADDED | WAIVER ADDED | DROPPED | TRADED
    player: str
    group: int = 0       # index of the ESPN activity item (a trade's players share it)
    to: str = ""         # TRADED only: the team receiving the player
    player_id: int | None = None
    topic_id: str = ""   # ESPN activity item id (one action; a trade's messages share it)
    msg_id: str = ""     # ESPN message id: unique per row, the key the live alerts remember
    team_id: int | None = None   # ESPN team ids: match our own moves on these, never on names
    to_id: int | None = None


VERB = {"FA ADDED": "added", "WAIVER ADDED": "claimed off waivers", "DROPPED": "dropped", "TRADED": "traded"}


def verb(t: Tx) -> str:
    """Plain wording for a move ("added", "claimed off waivers") instead of ESPN's "FA ADDED"."""
    return VERB.get(t.action, t.action.lower())


def parse_topics(topics: list[dict], team_names: dict[int, str], player_names: dict[int, str]) -> list[Tx]:
    """ESPN's raw communication topics -> transactions, newest first.

    Read raw (not via espn-api's Activity) because a trade message carries both `from` and `to`, and
    trades can be one-way (a player for nothing), so the receiver can't be inferred from the senders.
    """
    out = []
    for i, t in enumerate(topics):
        when = datetime.fromtimestamp(t["date"] / 1000)
        for m in t.get("messages", []):
            action = ACTION.get(m.get("messageTypeId"))
            if not action:
                continue
            key = {244: "from", 239: "for"}.get(m["messageTypeId"], "to")
            pid = m.get("targetId")
            team = team_names.get(m.get(key), "")
            player = player_names.get(pid, "")
            if team and player:
                out.append(Tx(when, team, action, player, i,
                              to=team_names.get(m.get("to"), "") if action == "TRADED" else "", player_id=pid,
                              topic_id=str(t.get("id") or ""), msg_id=str(m.get("id") or ""),
                              team_id=m.get(key), to_id=m.get("to") if action == "TRADED" else None))
    return sorted(out, key=lambda x: x.when, reverse=True)


def fetch_transactions(league, size: int = 50, types=(178, 180, 179, 181, 239, 244)) -> list[Tx]:
    import json
    filters = {"topics": {"filterType": {"value": ["ACTIVITY_TRANSACTIONS"]}, "limit": size,
                          "limitPerMessageSet": {"value": 25}, "offset": 0,
                          "sortMessageDate": {"sortPriority": 1, "sortAsc": False},
                          "sortFor": {"sortPriority": 2, "sortAsc": False},
                          "filterIncludeMessageTypeIds": {"value": list(types)}}}
    d = league.espn_request.league_get(extend="/communication/", params={"view": "kona_league_communication"},
                                       headers={"x-fantasy-filter": json.dumps(filters)})
    return parse_topics(d.get("topics", []), {t.team_id: t.team_name for t in league.teams}, league.player_map)


@dataclass
class Trade:
    when: datetime
    moves: list[tuple[str, str, str]]    # (from team, to team, player)

    @property
    def teams(self) -> frozenset:
        return frozenset(t for f, to, _ in self.moves for t in (f, to) if t)

    @property
    def sent(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {t: [] for t in sorted(self.teams)}
        for f, _, p in self.moves:
            out[f].append(p)
        return out

    def received(self, team: str) -> list[str]:
        return [p for _, to, p in self.moves if to == team]

    def describe(self) -> str:
        return "; ".join(f"{t} sends {', '.join(ps) or 'nothing'}" for t, ps in self.sent.items())


def group_trades(txs: list[Tx]) -> list[Trade]:
    """TRADED rows of one activity item = one trade."""
    by_group: dict[int, Trade] = {}
    for t in txs:
        if t.action == "TRADED":
            by_group.setdefault(t.group, Trade(t.when, [])).moves.append((t.team, t.to, t.player))
    return sorted(by_group.values(), key=lambda tr: tr.when, reverse=True)


@dataclass
class PlayerValue:
    ros: float     # raw rest-of-season FP (expected FP/G x games left)
    week: float    # raw FP this matchup (expected FP/G x games left in this matchup)
    fpg: float = 0.0


def side_value(players: list[str], values: dict[str, PlayerValue]) -> tuple[float, float]:
    vs = [values[p] for p in players if p in values]
    return sum(v.ros for v in vs), sum(v.week for v in vs)


ROUND_TRIP_DAYS = 14


def trade_flags(tr: Trade, values: dict[str, PlayerValue], earlier: list[Trade], txs: list[Tx],
                ranks: dict[str, int], week: WeekProjection | None, team_by_name: dict,
                week_start: datetime = datetime.min, sides: dict | None = None) -> list[str]:
    """Reasons a trade looks suspicious (empty = nothing flagged).

    `week_start`: start of the current matchup. Close-matchup checks only apply to trades made in it.
    `sides`: the trade analyst's per-team `Side` (value over replacement + lineup gain), from
    `assess_completed()`. When given, the value gap and dumping checks use value over replacement and
    each flag shows what the trade did to both lineups; without it they fall back to raw ROS FP.
    """
    flags = []
    teams = sorted(tr.teams)
    gets = {t: side_value(tr.received(t), values) for t in teams}   # (ros, week) each side receives
    gives = {t: side_value(tr.sent[t], values) for t in teams}
    missing = [p for _, _, p in tr.moves if p not in values]
    if missing:
        flags.append(f"no projection for {', '.join(missing)} (value check incomplete)")

    if sides and set(sides) >= set(teams):
        gets = {t: (sides[t].vor_gets, gets[t][1]) for t in teams}
        gives = {t: (sides[t].vor_gives, gives[t][1]) for t in teams}
    unit = "VOR" if sides else "ROS FP"
    if len(teams) == 2:
        a, b = teams
        ra, rb = gets[a][0], gets[b][0]
        gap, big = abs(ra - rb), max(ra, rb)
        if big > 0 and gap >= VALUE_GAP_MIN and gap / big >= VALUE_GAP:
            winner = a if ra > rb else b
            line = (f"value gap: {winner} gets {gap:.0f} more {unit} ({max(ra, rb):.0f} vs {min(ra, rb):.0f}, "
                    f"{gap / big:.0%} of the bigger side)")
            if sides:
                line += "; lineup gain " + ", ".join(f"{t} {sides[t].ros_gain:+.0f}" for t in teams)
            flags.append(line)
        for t in teams:
            if not tr.received(t):
                flags.append(f"one-way: {t} gets nothing back")

    for f, to, p in tr.moves:
        back = [e for e in earlier if e.when < tr.when and (to, f, p) in e.moves
                and tr.when - e.when <= timedelta(days=ROUND_TRIP_DAYS)]
        if back:
            h = (tr.when - back[0].when).total_seconds() / 3600
            flags.append(f"round trip: {p} went {to} -> {f} {back[0].when:%a %b %d %H:%M} and back {h:.0f}h later "
                         f"(a loan)")

    if any(e.teams == tr.teams and e.when < tr.when for e in earlier):
        flags.append(f"repeat pair: {' and '.join(teams)} have traded before this season")

    dl = current().trade_deadline
    if dl and dl - timedelta(days=DEADLINE_DAYS) <= tr.when <= dl:
        flags.append(f"deadline: {(dl - tr.when).days} days before the {dl:%b} {dl.day} deadline")

    for t in teams:
        r = ranks.get(t)
        playoff = current().playoff_teams
        if r and playoff and r > playoff and gives[t][0] > gets[t][0] + VALUE_GAP_MIN:
            flags.append(f"dumping: {t} is #{r} (outside the top {playoff}) and gives up "
                         f"{gives[t][0] - gets[t][0]:.0f} more {unit} than it gets")

    for t in teams:
        for p in tr.sent[t]:
            if any(x.team == t and x.player == p and x.action in ("FA ADDED", "WAIVER ADDED")
                   and timedelta(0) <= tr.when - x.when <= timedelta(days=FLIP_DAYS) for x in txs):
                flags.append(f"flip: {t} picked up {p} within {FLIP_DAYS} days before trading him")

    if week is not None and tr.when >= week_start:
        objs = {t: team_by_name.get(t) for t in teams}
        if len(teams) == 2 and all(objs.values()):
            m = week.margin(objs[teams[0]])
            if m and m[0] == objs[teams[1]]:
                flags.append(f"opponents: {teams[0]} and {teams[1]} play each other this week "
                             f"(projected {m[1]:+.0f}, {m[2]:.0%})")
        for t in teams:
            m = week.margin(objs[t]) if objs[t] is not None else None
            if not m or m[2] > CLOSE_MARGIN:
                continue
            opp, margin, share = m
            wk = gets[t][1] - gives[t][1]
            ros = gets[t][0] - gives[t][0]
            if abs(wk) < 1 and ros >= 0:
                continue
            line = (f"close matchup: {t} vs {opp.team_name} projected {margin:+.0f} ({share:.0%}); "
                    f"trade changes {t}'s week by {wk:+.0f} FP")
            if wk > 0 and ros < 0:
                line += f" while costing it {-ros:.0f} ROS FP (win now, pay later)"
            flags.append(line)
    return flags


def handoff_flags(txs: list[Tx], me_id: int, since: datetime = datetime.min,
                  values: dict[str, PlayerValue] | None = None) -> list[str]:
    """A drop followed by ANOTHER team adding the same player soon after (adds at or after `since`).
    Our own moves are skipped by ESPN team id (`me_id`): team names change mid-season.

    With `values`, only players at HANDOFF_MIN_FPG+ expected FP/G count (dropping a fringe player that
    someone else grabs off waivers is normal).
    """
    out = []
    drops = [t for t in txs if t.action == "DROPPED"]
    for d in drops:
        for a in txs:
            if (a.action in ("FA ADDED", "WAIVER ADDED") and a.player == d.player and a.team != d.team
                    and a.when >= since and timedelta(0) < a.when - d.when <= timedelta(hours=HANDOFF_HOURS)
                    and me_id not in (a.team_id, d.team_id)):
                v = values.get(d.player) if values is not None else None
                if values is not None and (v is None or v.fpg < HANDOFF_MIN_FPG):
                    continue
                h = (a.when - d.when).total_seconds() / 3600
                out.append(f"handoff: {d.team} dropped {d.player}" + (f" ({v.fpg:.1f} FP/G)" if v else "")
                           + f" {d.when:%a %H:%M}, {a.team} added him {h:.0f}h later")
    return out


# ---------------- agent entry point ----------------

@dataclass
class WatchReport:
    standings: list[StandingRow]
    me: str
    recent: list[Tx] = field(default_factory=list)          # other teams, last RECENT_HOURS
    trades: list[tuple[Trade, list[str]]] = field(default_factory=list)  # recent trades + flags
    handoffs: list[str] = field(default_factory=list)
    schedule_lines: list[str] = field(default_factory=list)
    close: list[str] = field(default_factory=list)          # close matchups this week (info)

    @property
    def flagged(self) -> list[str]:
        return [f"{tr.describe()}: {'; '.join(fl)}" for tr, fl in self.trades if fl] + self.handoffs

    @property
    def my_row(self) -> tuple[int, StandingRow] | None:
        return next(((i, r) for i, r in enumerate(self.standings, 1) if r.team == self.me), None)


def player_values(league, year: int, week_periods: list[int], today: int) -> dict[str, PlayerValue]:
    from agents.waiver_scout import asset_from_player, ros_value
    out = {}
    wp = set(week_periods)
    for t in league.teams:
        for p in t.roster:
            a = asset_from_player(p, year)
            out[a.name] = PlayerValue(ros_value(a, today), a.fp * sum(1 for q in a.games if q in wp), a.fp)
    return out


def unrostered_values(league, year: int, week_periods: list[int], names: set[str]) -> dict[str, PlayerValue]:
    """Values for traded players no longer on any roster (dropped since), via one player_info call."""
    from agents.waiver_scout import ros_value
    from core.models import PlayerView
    from core.projection import expected_fp
    ids = {pid: n for pid, n in league.player_map.items() if isinstance(pid, int) and n in names}
    if not ids:
        return {}
    got = league.player_info(playerId=list(ids))
    got = got if isinstance(got, list) else [got] if got else []
    wp, out = set(week_periods), {}
    for pl in got:
        games = [int(k) for k in pl.schedule if str(k).isdigit()]
        fp = expected_fp(PlayerView.from_espn(pl, year))
        out[pl.name] = PlayerValue(fp * sum(1 for g in games if g >= league.scoringPeriodId),
                                   fp * sum(1 for g in games if g in wp), fp)
    return out


def matchup_start(league) -> datetime:
    """Midnight starting the current matchup (from the calendar; ESPN's matchup_ids as a fallback)."""
    from core.schedule import matchup_calendar, period_date
    cal = matchup_calendar(league)
    ps = cal.periods(league.currentMatchupPeriod) if cal else []
    if not ps:
        ps = sorted(int(p) for p in league.matchup_ids.get(league.currentMatchupPeriod, []))
    d = period_date(league, ps[0]) if ps else None
    return datetime.combine(d, datetime.min.time()) if d else datetime.min


def schedule_lines(league) -> list[str]:
    from core.schedule import matchup_calendar
    cal = matchup_calendar(league)
    if cal is None:
        return ["Matchup calendar unavailable: using the 'ends Sunday' guess for matchup length."]
    cur = league.currentMatchupPeriod
    ps = cal.periods(cur)
    out = [f"Matchup {cur}: periods {ps[0]}-{ps[-1]} ({len(ps)} days)." if ps else f"Matchup {cur}: no periods."]
    if cal.playoff_from:
        rounds = [m for m in sorted(cal.periods_by_matchup) if m >= cal.playoff_from]
        out.append("Playoffs: " + ", ".join(f"R{i} = matchup {m} ({cal.days(m)} days, periods "
                                            f"{cal.periods(m)[0]}-{cal.periods(m)[-1]})"
                                            for i, m in enumerate(rounds, 1) if cal.periods(m)) + ".")
    if not cal.verified:
        out.append("!! Calendar does not match ESPN's matchup_ids (" + "; ".join(cal.notes)
                   + "). Falling back to the 'ends Sunday' guess.")
    return out


def run_watch(league, me, year: int, now: datetime, week: WeekProjection | None = None,
              assess=None) -> WatchReport:
    """`assess(trade) -> {team: Side} | None`: the trade analyst's valuation (see trade_flags)."""
    raw = league.espn_request.league_get(params={"view": "mMatchup"}).get("schedule", [])
    table = standings_table(league.teams, weekly_scores(raw, league.currentMatchupPeriod))
    rep = WatchReport(table, me.team_name, schedule_lines=schedule_lines(league))

    txs = fetch_transactions(league, size=50)
    all_trades = group_trades(fetch_transactions(league, size=100, types=(244,)))
    cutoff = now - timedelta(hours=RECENT_HOURS)
    rep.recent = [t for t in txs if t.when >= cutoff and t.team != me.team_name and t.action != "TRADED"]

    recent_trades = [tr for tr in all_trades if tr.when >= cutoff]
    periods = week.periods if week else []
    values = player_values(league, year, periods, league.scoringPeriodId)
    if recent_trades:
        values |= unrostered_values(league, year, periods, {p for tr in recent_trades for _, _, p in tr.moves}
                                    - set(values))
        ranks = {r.team: i for i, r in enumerate(table, 1)}
        by_name = {t.team_name: t for t in league.teams}
        start = matchup_start(league)
        for tr in recent_trades:
            sides = assess(tr) if assess else None
            rep.trades.append((tr, trade_flags(tr, values, all_trades, txs, ranks, week, by_name, start, sides)))
    rep.handoffs = handoff_flags(txs, me.team_id, cutoff, values)

    if week is not None:
        for h, a in week.pairs:
            m = week.margin(h)
            if m and m[2] <= CLOSE_MARGIN:
                rep.close.append(f"{h.team_name} vs {a.team_name}: projected {week.total(h):.0f}-{week.total(a):.0f}")
    return rep
