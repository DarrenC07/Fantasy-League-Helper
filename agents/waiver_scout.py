"""Waiver / streaming scout. Read-only: finds add/drop pairs and sizes them, never executes.

A move is valued by how much it improves OUR BEST LINEUP over the rest of the matchup
(marginal gain after slot limits), not by raw games x FP/G. Adding a player on a day
when every starting slot is already full of better players is worth ~0.

League rules that shape this (league settings, from ESPN's acquisitionSettings):
- the matchup acquisition limit; when ESPN sets it per scoring period, it is pooled per matchup
  (1 per period -> 7 per 7-day matchup, 14 per 2-week matchup).
- FREEAGENT adds are immediate; WAIVERS players clear at waiverProcessDate, and a team earlier
  in waiver order wins a contested claim.
- IR roster lock: a healthy player on IR blocks all adds until he is activated.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime

from espn_api.basketball.player import Player

from agents.lineup_optimizer import Candidate, optimize
from core.league_settings import tz_label
from core.models import PlayerView
from core.projection import expected_fp


@dataclass
class Asset:
    """A player as the scout sees him: per-game value, games by period, availability."""
    name: str
    eligible: set[str]
    fp: float                          # expected FP per game played (after injury status)
    games: dict[int, datetime]         # period -> tip-off
    current_slot: str = "BE"
    available_from: int = 0            # first period he could score for us
    status: str = "ROSTER"             # ROSTER | FREEAGENT | WAIVERS
    view: PlayerView | None = field(default=None, repr=False)
    clears: datetime | None = None     # WAIVERS only: when the claim processes
    player_id: int | None = None
    # Projection adjustments (core/availability.py, set by agents/adjustments.apply):
    availability: float = 1.0          # share of rest-of-season games he is likely to play
    pw: dict[int, float] = field(default_factory=dict)   # per-period role / rest multipliers
    adj: object = field(default=None, repr=False)        # the Adjustment behind them (for "why" text)

    def weight(self, period: int, ros: bool = False) -> float:
        """Multiplier on his per-game value for one game: role/rest always, availability on ROS games only."""
        return self.pw.get(period, 1.0) * (self.availability if ros else 1.0)

    def candidate(self, period: int, now: datetime, ros: bool = False, repl_fp: float | None = None) -> Candidate:
        """`ros` + `repl_fp` (lineup value over the rest of the season, trade analyst): availability costs only
        his margin over `repl_fp`, because on nights he sits the bench or a replacement plays:
        value = fp - (1 - availability) x max(0, fp - repl_fp). Without `repl_fp`: fp x availability."""
        tip = self.games.get(period)
        plays = tip is not None and period >= self.available_from
        locked = plays and tip <= now
        return Candidate(self.name, self.eligible, self.game_value(period, ros, repl_fp) if plays else 0.0,
                         self.current_slot, locked)

    def game_value(self, period: int, ros: bool = False, repl_fp: float | None = None) -> float:
        if ros and repl_fp is not None:
            fp = self.fp - (1 - self.availability) * max(0.0, self.fp - repl_fp)
            return fp * self.pw.get(period, 1.0)
        return self.fp * self.weight(period, ros)


def playable(a: Asset, period: int, now_by_period: dict[int, datetime]) -> bool:
    """He has a game that period, can play for us by then, and it hasn't tipped yet (a tipped game is locked:
    an add made now can't score in it)."""
    tip = a.games.get(period)
    return tip is not None and period >= a.available_from and tip > now_by_period.get(period, datetime.min)


def best_week(assets: list[Asset], periods: list[int], now_by_period: dict[int, datetime]) -> float:
    """Sum of best-lineup projected FP over the given periods."""
    return sum(optimize([a.candidate(p, now_by_period[p]) for a in assets]).projected for p in periods)


BASE_POSITIONS = ("PG", "SG", "SF", "PF", "C")


def base_positions(a: Asset) -> set[str]:
    return {p for p in a.eligible if p in BASE_POSITIONS} or set(BASE_POSITIONS)


@dataclass
class Replacement:
    """Replacement level for rest-of-season value: the best FREE AGENT (immediate add, not waivers,
    MIN_GP+ games) sharing a base position (PG/SG/SF/PF/C), valued by raw ROS FP after this matchup.

    A rostered player is only worth what he adds over the player we could pick up for free in his
    place, so ROS cost = ros(player) - ros(best compatible FA), floored at 0 (dropping someone below
    replacement costs nothing: a better player is sitting on the wire).
    """
    by_pos: dict[str, list[tuple[float, str]]] = field(default_factory=dict)  # best first, top few

    @classmethod
    def from_pool(cls, pool: list[Asset], ros_from: int, min_gp: int | None = None, keep: int = 4,
                  value=None):
        """`value(asset) -> ROS FP` overrides raw ros_value(a, ros_from) (the trade analyst passes its
        weighted rest-of-season value so trades and the scout share one replacement method)."""
        min_gp = MIN_GP if min_gp is None else min_gp
        by_pos: dict[str, list[tuple[float, str]]] = {}
        for a in pool:
            if a.status != "FREEAGENT" or a.fp <= 0 or (a.view is not None and a.view.gp < min_gp):
                continue
            r = value(a) if value else ros_value(a, ros_from)
            for pos in base_positions(a):
                by_pos.setdefault(pos, []).append((r, a.name))
        return cls({k: sorted(v, reverse=True)[:keep] for k, v in by_pos.items()})

    def level(self, a: Asset, exclude: set[str] = frozenset()) -> tuple[float, str | None]:
        """(ROS FP, name) of the best compatible free agent other than `a` and `exclude`."""
        best: tuple[float, str | None] = (0.0, None)
        for pos in base_positions(a):
            for r, name in self.by_pos.get(pos, []):
                if name == a.name or name in exclude:
                    continue
                if r > best[0]:
                    best = (r, name)
                break
        return best


@dataclass
class Move:
    add: Asset
    drop: Asset
    week_gain: float       # change in our best-lineup FP for the rest of this matchup
    add_games: int         # games the add can play for us this matchup
    ros_add: float         # raw rest-of-season FP (fp x games left), before lineup limits
    ros_drop: float

    ros_weight: float = 0.5
    share_add: float = 1.0         # availability of the add / the drop (VOR is on the margin, see over_replacement)
    share_drop: float = 1.0
    repl_add: float = 0.0          # replacement-level ROS at the add's positions (excluding him)
    repl_drop: float = 0.0         # ... at the drop's positions (excluding the add)
    repl_add_name: str | None = None
    repl_drop_name: str | None = None

    @property
    def vor_add(self) -> float:
        return max(0.0, self.ros_add - self.share_add * self.repl_add)

    @property
    def drop_cost(self) -> float:
        """ROS FP we lose by dropping him, over the best compatible free agent (on the games he plays)."""
        return max(0.0, self.ros_drop - self.share_drop * self.repl_drop)

    @property
    def ros_delta(self) -> float:
        """ROS change measured against replacement level (raw ROS when no replacement is given)."""
        return self.vor_add - self.drop_cost

    @property
    def score(self) -> float:
        """This week's gain plus discounted rest-of-season change.

        ROS is value over replacement (raw FP after this matchup, before lineup limits, minus the best
        compatible free agent's) and further-out projections are shakier, so it counts at ros_weight.
        A pure stream that burns a real player scores low; burning a replaceable one costs little.
        """
        return self.week_gain + self.ros_weight * self.ros_delta


def evaluate(roster: list[Asset], pool: list[Asset], periods: list[int],
             now_by_period: dict[int, datetime], ros_from: int, ros_weight: float = 0.5,
             repl: Replacement | None = None) -> list[Move]:
    """Best drop for each free agent (by score), moves ranked by score.

    `repl`: replacement level for ROS (see Replacement). None = raw ROS (replacement level 0).

    Only moves that help THIS matchup (week_gain > 0) are returned: the scout spends
    acquisitions, so every move must pay off now. Pure ROS upgrades belong to trade/roster review.
    """
    base = best_week(roster, periods, now_by_period)
    moves = []
    for fa in pool:
        add_games = sum(1 for p in periods if playable(fa, p, now_by_period))
        if fa.fp <= 0 or add_games == 0:
            continue
        best = None
        for d in roster:
            trial = [a for a in roster if a is not d] + [fa]
            ra, rd = (repl.level(fa), repl.level(d, {fa.name})) if repl else ((0.0, None), (0.0, None))
            m = Move(fa, d, best_week(trial, periods, now_by_period) - base, add_games,
                     ros_value(fa, ros_from), ros_value(d, ros_from), ros_weight,
                     share_add=fa.availability, share_drop=d.availability,
                     repl_add=ra[0], repl_drop=rd[0], repl_add_name=ra[1], repl_drop_name=rd[1])
            if m.week_gain > 0 and (best is None or m.score > best.score):
                best = m
        if best:
            moves.append(best)
    return sorted(moves, key=lambda m: -m.score)


def over_replacement(a: Asset, ros: float, level: float) -> float:
    """ROS FP over replacement. Availability discounts only his MARGIN: on nights he sits, a bench or
    replacement player fills the slot, so those games are a wash, not a loss of his whole value.
    = availability x (healthy-equivalent ROS - level), floored at 0 (= ros - level without adjustments)."""
    share = a.availability if a.availability > 0 else 1.0
    return max(0.0, ros - share * level)


def ros_value(a: Asset, from_period: int) -> float:
    """Raw rest-of-season FP: per-game value x his games from `from_period`, each discounted by
    availability and any role / rest multiplier."""
    return a.fp * sum(a.weight(p, ros=True) for p in a.games if p >= from_period)


# ---------------- ESPN adapters ----------------

def asset_from_player(p, year: int, status: str = "ROSTER", available_from: int = 0) -> Asset:
    from agents import adjustments
    v = PlayerView.from_espn(p, year)
    games = {int(k): g["date"] for k, g in p.schedule.items() if str(k).isdigit()}
    a = Asset(p.name, set(p.eligibleSlots), expected_fp(v), games,
              p.lineupSlot or "BE", available_from, status, v, player_id=p.playerId)
    return adjustments.apply(a)


def roster_assets(team, year: int) -> list[Asset]:
    """Active roster only: IR players can't be dropped for value or start."""
    return [asset_from_player(p, year) for p in team.roster if p.lineupSlot != "IR"]


def fetch_pool(league, size: int = 200) -> list[tuple[Player, str, datetime | None]]:
    """FREEAGENT + WAIVERS players WITH their NBA schedule (espn-api's free_agents() drops it)."""
    return fetch_players(league, {
        "filterStatus": {"value": ["FREEAGENT", "WAIVERS"]},
        "limit": size,
        "sortPercOwned": {"sortPriority": 1, "sortAsc": False},
    })


def fetch_players(league, player_filter: dict) -> list[tuple[Player, str, datetime | None]]:
    """(Player with schedule, status FREEAGENT | WAIVERS | ONTEAM, waiver clear time) for a kona filter.

    `fetch_players_by_id(league, ids)` reads specific players' live status (the alerts use it).
    """
    data = league.espn_request.league_get(
        params={"view": "kona_player_info", "scoringPeriodId": league.scoringPeriodId},
        headers={"x-fantasy-filter": json.dumps({"players": player_filter})})
    out = []
    for entry in data["players"]:
        clears = entry.get("waiverProcessDate")
        out.append((Player(entry, league.year, league.pro_schedule),
                    entry.get("status", "FREEAGENT"),
                    datetime.fromtimestamp(clears / 1000) if clears else None))
    return out


def fetch_players_by_id(league, ids: list[int]) -> list[tuple[Player, str, datetime | None]]:
    return fetch_players(league, {"filterIds": {"value": list(ids)}}) if ids else []


def first_period_after(league, when: datetime, start: int) -> int:
    """First scoring period whose games all tip after `when` (when a cleared waiver can play)."""
    from core.timing import slate
    for p in range(start, start + 14):
        s = slate(league, p)
        if s.tips and s.first_tip > when:
            return p
    return start + 14


def acquisition_budget(league, team) -> tuple[int, int]:
    """(used, limit) for the current matchup. Limit = per-period limit x matchup days."""
    d = league.espn_request.league_get(params={"view": "mTeam"})
    raw = next(t for t in d["teams"] if t["id"] == team.team_id)
    used = int(raw.get("transactionCounter", {}).get("matchupAcquisitionTotals", {})
               .get(str(league.currentMatchupPeriod), 0))
    from core.league_settings import current
    s = current()
    per = s.acq_limit
    if per is None:
        return used, 99
    if s.acq_per_period:
        from core.schedule import matchup_calendar
        cal = matchup_calendar(league)
        days = cal.days(league.currentMatchupPeriod) if cal and cal.verified else 0
        return used, per_period_limit(per, days)
    return used, int(per)


def waiver_position(league, team) -> tuple[int | None, int]:
    """(our waiverRank, number of teams), read live (1 = first claim). (None, n) if ESPN doesn't say."""
    raw = league.espn_request.league_get(params={"view": "mTeam"})["teams"]
    return next((t.get("waiverRank") for t in raw if t["id"] == team.team_id), None), len(raw)


def claim_text(clears: datetime, keep: str, rank: int | None, teams: int, tz: str) -> str:
    pos = f"; we're #{rank} of {teams} in waiver order" if rank else ""
    return (f"Waiver claim, processes {clears:%a %b %d %H:%M} {tz}{pos}. If a team earlier in waiver order "
            f"claims him we lose him (and keep {keep}).")


def per_period_limit(per: float, days: int) -> int:
    """Matchup limit when ESPN's limit is per scoring period: per x the matchup's days (7 if unknown).

    A 2-week matchup (an All-Star week folded into its neighbour, 2-week playoff rounds) gets 14.
    """
    return int(round(per * (days or 7)))


def matchup_periods(league, win, now: datetime) -> tuple[list[int], dict[int, datetime], int]:
    """(periods left in this matchup we can still affect, lock time per period, first ROS period).

    Shared by the scout and the IR agent so both value moves over the same days. `win` = the window of the roster moves
    (core.timing.roster_window).
    """
    from datetime import date

    from core.schedule import remaining_matchup_periods
    from core.timing import slate

    today = league.scoringPeriodId
    s_today = slate(league, today)
    anchor = s_today.first_tip.date() if s_today.tips else date.today()
    first = today if win.phase == "games_live" else win.target_period
    periods = [p for p in remaining_matchup_periods(league, anchor) if p >= first]
    now_by_period = {p: (now if p == today else datetime.min) for p in periods}
    ros_from = (periods[-1] if periods else first) + 1  # "rest of season" = after this matchup
    return periods, now_by_period, ros_from


def scout_moves(league, team, year: int, win, now: datetime, raw_pool=None):
    """Full scout pipeline: (ranked moves, periods evaluated, pool assets, replacement level).
    `raw_pool`: fetch_pool()'s result when the caller already has it (the daily run shares one fetch)."""
    today = league.scoringPeriodId
    periods, now_by_period, ros_from = matchup_periods(league, win, now)
    first = periods[0] if periods else win.target_period

    pool = []
    for p, status, clears in (raw_pool if raw_pool is not None else fetch_pool(league)):
        avail = first_period_after(league, clears, today) if status == "WAIVERS" and clears else first
        asset = asset_from_player(p, year, status, avail)
        asset.clears = clears if status == "WAIVERS" else None
        pool.append(asset)
    repl = Replacement.from_pool(pool, ros_from)
    moves = evaluate(roster_assets(team, year), pool, periods, now_by_period, ros_from, repl=repl)
    return moves, periods, pool, repl


__all__ = ["Asset", "Move", "Replacement", "evaluate", "best_week", "matchup_periods"]


# ---------------- Agent entry point: filtered, double-checked proposals ----------------

MIN_GP = 5             # fewer games than this = sample too small to spend an acquisition on
MIN_WEEK_GAIN = 10.0   # a pure stream must add this much this matchup...
MIN_EDGE = 2.0         # ...or the add must beat the drop by this many expected FP/G (a real upgrade)
DETAIL = 3             # proposals per run
TOP_STREAMS = 3        # always shown, even below the bar (informational)


def stamp(move: dict, win, closes_at: datetime | None) -> dict:
    """Date-scope a move: the decision-window day and deadline go into the id.

    The same add/drop or IR move proposed on a later day gets a NEW id, so an approval from an
    earlier window can never match it (action tracking relies on this).
    """
    return {**move, "period": win.target_period,
            "closes_at": closes_at.isoformat(timespec="minutes") if closes_at else None}


def add_drop_move(fa: Asset, drop_name: str, drop_id: int, waiver: bool, win, closes_at) -> dict:
    return stamp({"add": fa.name, "add_id": fa.player_id, "drop": drop_name, "drop_id": drop_id,
                  "via": "waivers" if waiver else "free_agent"}, win, closes_at)


def form_asset(a: Asset) -> Asset:
    """The same asset valued on actual form only (season + L15, no ESPN prior). Status, availability and
    role / rest multipliers carry over: only the per-game baseline changes."""
    from dataclasses import replace

    from core.projection import form_fp, per_game_fp
    v = a.view
    if v is None:
        return a
    base, form = per_game_fp(v), form_fp(v)
    fp = 0.0 if not form else (a.fp * form / base if base > 0 else form)
    return replace(a, fp=fp)


def form_move(roster: list[Asset], m: Move, periods: list[int], now_by_period: dict[int, datetime], ros_from: int,
              repl: "Replacement | None") -> Move:
    """Move `m` re-valued on actual form for both sides (same drop, same days, same replacement level)."""
    fa, dr = form_asset(m.add), form_asset(m.drop)
    base = best_week([form_asset(x) for x in roster], periods, now_by_period)
    trial = [form_asset(x) for x in roster if x.name != m.drop.name] + [fa]   # by name: callers rebuild rosters
    return Move(fa, dr, best_week(trial, periods, now_by_period) - base, m.add_games,
                ros_value(fa, ros_from), ros_value(dr, ros_from), m.ros_weight,
                share_add=m.share_add, share_drop=m.share_drop, repl_add=m.repl_add, repl_drop=m.repl_drop,
                repl_add_name=m.repl_add_name, repl_drop_name=m.repl_drop_name)


def worth(m: Move, fm: Move | None) -> bool:
    """The scout's bar. A stream must add MIN_WEEK_GAIN on the blended projection AND on actual form (a prior-heavy
    add with a few weak games is not a stream), or the add must be a MIN_EDGE FP/G upgrade on both. Either way the
    score (week + 0.5 x ROS) must stay positive on both. `fm` = form_move(); None = projection only."""
    def ok(x: Move) -> bool:
        return x.score > 0 and x.week_gain >= MIN_WEEK_GAIN
    if m.score <= 0:
        return False
    if edge(m) >= MIN_EDGE and (fm is None or fm.score > 0):
        return True
    return ok(m) and (fm is None or ok(fm))


def edge(m: Move) -> float:
    """Per-game upgrade that must hold on the blended projection AND on actual form (no prior)."""
    from core.projection import form_fp

    def form(a: Asset) -> float:
        return (form_fp(a.view) or 0) if a.view is not None else a.fp
    return min(m.add.fp - m.drop.fp, form(m.add) - form(m.drop))


@dataclass
class ScoutReport:
    used: int
    limit: int
    blocked: list                          # healthy players on IR (IR lock blocks adds)
    periods: list[int] = field(default_factory=list)
    pool_size: int = 0
    small: list[Move] = field(default_factory=list)     # watch list: under MIN_GP games
    streams: list[Move] = field(default_factory=list)   # one-week streams whose ROS cost outweighs the week (skipped)
    shown: list[Move] = field(default_factory=list)     # score > 0, ranked
    worth: list[Move] = field(default_factory=list)     # clears the bar
    top_streams: list[Move] = field(default_factory=list)  # best TOP_STREAMS by week gain, bar or not
    proposals: list = field(default_factory=list)       # Proposal for worth[:DETAIL]
    now_by_period: dict = field(default_factory=dict)   # lock time per period (live day: now)
    form: dict = field(default_factory=dict)            # id(move) -> the move re-valued on actual form
    ir_watch: list[tuple[str, str, str]] = field(default_factory=list)  # (name, status, latest line)
    lowest_active: list[Asset] = field(default_factory=list)
    replacement: Replacement | None = None              # shared with the IR agent
    pool: list[Asset] = field(default_factory=list, repr=False)  # FA/waiver assets (reused by the trade analyst)

    def days(self, a: Asset) -> str:
        ps = [p for p in self.periods if playable(a, p, self.now_by_period)]
        return " ".join(a.games[p].strftime("%a") for p in ps)


def run_scout(league, team, year: int, win, now: datetime, raw_pool=None) -> ScoutReport:
    from agents import adjustments
    from agents.lineup_optimizer import healthy_on_ir
    from agents.news_monitor import check_lines, latest_injury_line
    from core.proposal import Proposal
    from core.timing import roster_deadline

    used, limit = acquisition_budget(league, team)
    rep = ScoutReport(used, limit, healthy_on_ir(team, year))
    ir = [p for p in team.roster if p.lineupSlot == "IR"]
    rep.lowest_active = sorted(roster_assets(team, year), key=lambda a: a.fp)[:3]

    if used < limit:
        moves, rep.periods, pool, rep.replacement = scout_moves(league, team, year, win, now, raw_pool)
        rep.pool, rep.pool_size = pool, len(pool)
        rep.small = [m for m in moves if m.add.view.gp < MIN_GP]
        rep.streams = [m for m in moves if m.add.view.gp >= MIN_GP and m.score <= 0]
        rep.shown = [m for m in moves if m.add.view.gp >= MIN_GP and m.score > 0]
        today = league.scoringPeriodId
        rep.now_by_period = {p: (now if p == today else datetime.min) for p in rep.periods}
        roster = roster_assets(team, year)
        ros_from = (rep.periods[-1] if rep.periods else win.target_period) + 1
        for m in rep.shown:
            if m.week_gain >= MIN_WEEK_GAIN or edge(m) >= MIN_EDGE:   # projection bar first: form check costs time
                rep.form[id(m)] = form_move(roster, m, rep.periods, rep.now_by_period, ros_from, rep.replacement)
        rep.worth = [m for m in rep.shown if id(m) in rep.form and worth(m, rep.form[id(m)])]
        rep.top_streams = sorted((m for m in moves if m.add.view.gp >= MIN_GP),
                                 key=lambda m: -m.week_gain)[:TOP_STREAMS]

    # Double-check: game logs + news for proposal players and IR players (one player_info call).
    by_name = {p.name: p for p in team.roster}
    top = rep.worth[:DETAIL]
    ids = {m.add.player_id for m in top} | {by_name[m.drop.name].playerId for m in top} | {p.playerId for p in ir}
    info = {}
    if ids:
        got = league.player_info(playerId=list(ids), include_news=True)
        info = {p.playerId: p for p in (got if isinstance(got, list) else [got])}

    rank = (None, 0)
    if any(m.add.status == "WAIVERS" and m.add.clears for m in top):
        try:
            rank = waiver_position(league, team)
        except Exception:  # noqa: BLE001 - the claim text just omits the position
            pass
    for m in top:
        fa, dr, fm = m.add, m.drop, rep.form[id(m)]
        drop_id = by_name[dr.name].playerId
        waiver = fa.status == "WAIVERS" and fa.clears is not None
        checks = []
        for who, pid in (("Add", fa.player_id), ("Drop", drop_id)):
            if pid in info:
                checks += [f"[{who}] {line}" for line in check_lines(info[pid], year, win.stats_final_through, now)]
        dv = dr.view
        first = min((p for p in rep.periods if playable(fa, p, rep.now_by_period)), key=lambda p: fa.games[p])
        first_tip = roster_deadline(league, first, fa.games[first])     # rosters may lock before his own game
        closes = fa.clears if waiver else first_tip
        tz = tz_label()
        adj = adjustments.why(fa.name, dr.name)
        if rep.blocked:
            checks.insert(0, "BLOCKED: IR roster lock (" + ", ".join(v.name for v in rep.blocked)
                          + " healthy on IR). This add is impossible until he is activated.")
        rep.proposals.append(Proposal(
            kind="add_drop",
            move=add_drop_move(fa, dr.name, drop_id, waiver, win, closes),
            title=f"ADD {fa.name}, DROP {dr.name}",
            why=f"{m.add_games} usable games ({rep.days(fa)}). Per game: {fa.fp:.1f} expected "
                f"({fm.add.fp:.1f} on actual form) vs {dr.fp:.1f} ({fm.drop.fp:.1f}) for {dr.name}. This week "
                f"{m.week_gain:+.1f} on the projection, {fm.week_gain:+.1f} on actual form; clears the bar on both."
                + (f" ROS adjusted for {adj}." if adj else ""),
            week_fp=round(m.week_gain, 1), ros_fp=round(m.ros_delta),
            give_up=f"{dr.name}: {dv.fpg_season or 0:.1f} FP/G season, "
                    f"{'-' if dv.fpg_l15 is None else f'{dv.fpg_l15:.1f}'} L15; ROS cost {-m.drop_cost:+.0f} FP over "
                    f"replacement ({m.repl_drop_name or 'no compatible FA'}). Uses 1 of {limit - used} acquisitions.",
            closes_at=closes,
            how=(claim_text(fa.clears, dr.name, *rank, tz) if waiver
                 else f"Free-agent add (immediate). Do it before {first_tip:%a %b %d %H:%M} {tz}."),
            checks=checks,
        ))

    for p in ir:
        line = latest_injury_line(info[p.playerId], now) if p.playerId in info else "no news fetched"
        rep.ir_watch.append((p.name, p.injuryStatus, line))
    return rep
