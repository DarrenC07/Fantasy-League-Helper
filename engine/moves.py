"""Add/drop and IR moves on the engine's outlook (phase E of the engine rebuild). Read-only: proposes, never moves.

A move is valued on the same per-game outlook as the lineup (engine/lineup.py day_outlook: P(plays) x projected FP),
in two parts:
- WEEK: the lineup-aware gain over the rest of the matchup. For every remaining day the best lineup is solved with
  and without the move (engine/lineup.optimize, the league's slots from ESPN); the gain is the difference in
  expected FP. Adding a player on a day when every slot is already full of better players is worth ~0, so the
  number shows what a move really adds, not games x FP/G volume.
- ROS (after this matchup): value over replacement. A player's per-game value = long-run P(plays) x his projected
  FP; replacement = the best compatible free agent (shares a base position, immediate add, MIN_GP+ games), other
  than the player being added. ROS value = his remaining team games x max(0, per-game value - replacement's).

  score = week gain + ros_weight x ROS value of the add - DROP_WEIGHT x ROS value of the drop

  Drops count at FULL weight (DROP_WEIGHT = 1): a dropped player above replacement is claimed and gone for good,
  while an add's future is uncertain (he can be dropped again), so its ROS counts at ros_weight (0.15 / 0.25 /
  0.40 by standings, `ros_weight()`). A player at or below replacement costs nothing to drop: a better one sits on
  the wire.

Hard rules:
- IR before any drop: when a roster spot is needed and an active player is OUT with an IR slot open, the move is
  "move him to IR, add X" (no drop).
- Protected: never propose dropping a player whose actual-form FP/G (season, games played) is PROTECT_MARGIN+
  above the best free agent at his positions, unless he is out for the season. This also guards against a long
  absence with no injury tag (history before the recorder) reading as a near-zero P(plays).
- Healthy on IR: with ESPN's IR roster lock, a player on IR who is no longer OUT blocks every add. He is flagged
  first: swap him with an OUT active player if there is one, else activate him and drop the cheapest player (same
  valuation as any drop).
- Hot streaks: NOT discounted. Tested on this season's adds (all teams, Oct 19 - Dec 6): managers add after hot
  streaks (last-5 +6.7 FP/G over the season average for the hottest third) and those players regress, but the
  engine projection already keeps only ~16% of a streak (actual: ~13%); the bias on hot adds was -0.15 FP/G, slope
  CI spanning 0. Regression only hurts a manager reading last-5 form.

Pure functions of a `Board` (roster, pool, outlooks); the live board comes from `board_live`, the replay builds
its own (engine/move_replay.py). Proposals keep the contract: the move, why, week and ROS impact, what we give up,
closes_at.
"""
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta

from engine.availability import StreakTable, p_plays
from engine.lineup import FLOOR_W, Cand, Outlook, optimize

BASE_POSITIONS = ("PG", "SG", "SF", "PF", "C")
IR_TAGS = ("OUT", "INJURY_RESERVE", "SUSPENSION")     # tags that put a player out (ESPN allows IR for OUT)
DROP_WEIGHT = 1.0          # drops: ROS loss at full weight (irreversible)
PROTECT_MARGIN = 3.0       # actual FP/G this far above the best compatible FA: never dropped (unless out for season)
MIN_GP = 5                 # replacement level and the protected rule only read free agents with this many games
PROTECT_MIN_GP = 3         # fewer games played this season: too little to judge, never proposed as a drop
MIN_SCORE = 20.0           # a move must score above this: same FP per team-week in replay as no bar, a third fewer adds
ADD_CANDS = 25             # pool players fully evaluated (by week EV) ...
ROS_CANDS = 10             # ... plus the best by per-game value
DROP_CANDS = 6             # cheapest drops tried per add
ROS_WEIGHTS = {"bubble": 0.15, "normal": 0.25, "safe": 0.40}
FORM_CAP = False           # cap a free agent's ROS per-game value at his actual season form (FP/G played)
MIN_EDGE = 0.0             # an add must beat the drop by this many expected FP per game (0 = off)
ROS_MODE = "vor"           # "vor": add and drop each over replacement; "direct": add's ROS minus the drop's


@dataclass(frozen=True, slots=True)
class Asset:
    """A player as the move engine sees him."""
    player_id: int
    name: str
    eligible: frozenset                 # starting slots he can fill
    slot: str = "BE"                    # roster slot ("IR", "BE", a starting slot); pool players "FA"
    status: str = "ROSTER"              # ROSTER | FREEAGENT | WAIVERS
    available_from: str = ""            # first day he can score for us (ISO; waivers: after the claim clears)
    tag: str | None = None              # injury tag now
    out_for_season: bool = False
    expected_return: str | None = None
    fpg: float | None = None            # actual form: season FP/G on games played
    gp: int = 0

    @property
    def positions(self) -> frozenset:
        base = frozenset(p for p in self.eligible if p in BASE_POSITIONS)
        return base or frozenset(BASE_POSITIONS)

    @property
    def out(self) -> bool:
        return self.tag in IR_TAGS


@dataclass
class Board:
    """Everything a move decision reads, as known before the target day's first tip."""
    day: str                                        # target day (first day a move can count)
    days: list[str]                                 # target day .. end of the matchup
    slots: tuple[str, ...]                          # starting slots
    roster: list[Asset]                             # our roster, IR included
    pool: list[Asset]                               # free agents and waiver players
    outlooks: dict[str, dict[int, Outlook]]         # day -> player -> outlook
    per_game: dict[int, float]                      # long-run expected FP per team game (P(plays) x FP)
    ros_games: dict[int, int]                       # team games after the matchup (rest of the season horizon)
    active_cap: int
    ir_slots: int
    floor_w: float = FLOOR_W
    _cache: dict = field(default_factory=dict, repr=False)

    @property
    def active(self) -> list[Asset]:
        return [a for a in self.roster if a.slot != "IR"]

    @property
    def on_ir(self) -> list[Asset]:
        return [a for a in self.roster if a.slot == "IR"]

    def day_ev(self, day: str, ids: frozenset) -> float:
        key = (day, ids)
        if key not in self._cache:
            looks = self.outlooks.get(day, {})
            elig = {a.player_id: a.eligible for a in self.roster + self.pool}
            cands = []
            for pid in ids:
                o = looks.get(pid)
                if o is None or o.game is None:
                    continue
                fl = o.p * o.floor if o.floor is not None else o.ev
                cands.append(Cand(pid, str(pid), elig.get(pid, frozenset()), o.ev, fl))
            self._cache[key] = optimize(cands, self.slots, self.floor_w).ev if cands else 0.0
        return self._cache[key]

    def week_ev(self, ids: set[int], late: dict[int, str] | None = None,
                until: dict[int, str] | None = None) -> float:
        """Best-lineup expected FP over the remaining matchup days; `late` = player -> first day he counts;
        `until` = player (not in `ids`) -> first day he no longer counts (a waiver claim's drop plays until the
        claim processes)."""
        late, until = late or {}, until or {}
        tot = 0.0
        for d in self.days:
            day_ids = {p for p in ids if late.get(p, "") <= d} | {p for p, u in until.items() if d < u}
            tot += self.day_ev(d, frozenset(day_ids))
        return tot

    def ros(self, a: Asset) -> float:
        if a.out_for_season:
            return 0.0
        return self.per_game.get(a.player_id, 0.0) * self.ros_games.get(a.player_id, 0)


@dataclass
class Move:
    kind: str                       # "add_drop" | "add" (open spot) | "ir_add" (OUT player to IR, then add)
    #                                 | "activate_swap" | "activate_drop"
    add: Asset | None = None
    drop: Asset | None = None
    to_ir: Asset | None = None
    activate: Asset | None = None
    week_gain: float = 0.0
    ros_add: float = 0.0            # add's ROS value over replacement (before ros_weight)
    drop_cost: float = 0.0          # drop's ROS value over replacement (lost at DROP_WEIGHT)
    ros_weight: float = 0.25
    repl_add: str | None = None
    repl_drop: str | None = None
    add_games: int = 0
    drop_w: float = DROP_WEIGHT
    ros_direct: float | None = None   # ros_mode "direct": the add's ROS minus the drop's (when positive)
    notes: list[str] = field(default_factory=list)

    @property
    def score(self) -> float:
        return self.week_gain + self.ros_weight * self.ros_add - self.drop_w * self.drop_cost

    @property
    def ros_fp(self) -> float:
        """Rest-of-season impact over replacement, unweighted (for the proposal's ros_fp)."""
        return self.ros_add - self.drop_cost


@dataclass
class MovesResult:
    moves: list[Move]                       # ranked add moves (score > min_score)
    ir_fixes: list[Move]                    # healthy-on-IR fixes (first: they block adds)
    healthy_on_ir: list[Asset]
    best_by_add: list[Move]                 # every evaluated add's best option (diagnostics, below the bar too)
    base_week: float


def ros_weight(points: dict[int, float], team_id: int, playoff_teams: int, per_week: float = 2.0,
               weeks_left: int | None = None, before_deadline: bool = True) -> tuple[float, str]:
    """ROS weight from the standings (`points` = standings points per team: wins, plus any bonus the league counts).
    Margin to the playoff cut line in weekly results (`per_week` = most points one week gives): in a playoff spot,
    the lead over the first team out; outside, the (negative) gap to the last team in. Under 1 week = bubble or
    below (0.15), 2+ weeks = safe (0.40), else normal (0.25). After the deadline a margin above the weeks left is
    clinched (0.40; the caller values playoff weeks)."""
    if team_id not in points or playoff_teams <= 0 or playoff_teams >= len(points):
        return ROS_WEIGHTS["normal"], "normal (no standings)"
    order = sorted(points, key=lambda t: (-points[t], t))
    rank = order.index(team_id)
    line = points[order[playoff_teams]] if rank < playoff_teams else points[order[playoff_teams - 1]]
    margin = (points[team_id] - line) / per_week
    if rank >= playoff_teams:
        margin = min(margin, -0.0)
    if not before_deadline and weeks_left is not None and margin > weeks_left:
        return ROS_WEIGHTS["safe"], f"clinched (+{margin:.1f} weeks)"
    if margin < 1:
        return ROS_WEIGHTS["bubble"], f"bubble or below ({margin:+.1f} weeks vs the cut line)"
    if margin >= 2:
        return ROS_WEIGHTS["safe"], f"safe (+{margin:.1f} weeks)"
    return ROS_WEIGHTS["normal"], f"normal (+{margin:.1f} weeks)"


def min_gp(board: Board) -> int:
    """Games a free agent needs to set replacement level: MIN_GP, less in the season's first weeks (60% of the most
    games any pool player has), so week one still has a replacement level."""
    most = max((a.gp for a in board.pool), default=0)
    return max(1, min(MIN_GP, int(0.6 * most)))


def _replacement(board: Board) -> list[tuple[float, Asset]]:
    """Free agents who can play for us now (immediate adds, not OUT) with enough games (min_gp), by per-game value,
    best first."""
    k = min_gp(board)
    out = [(board.per_game.get(a.player_id, 0.0), a) for a in board.pool
           if a.status == "FREEAGENT" and not a.out and a.gp >= k]
    return sorted(out, key=lambda x: -x[0])


def _level(repl: list[tuple[float, Asset]], who: Asset, exclude: set[int], rank: int = 1) -> tuple[float, Asset | None]:
    """The `rank`-th best compatible free agent (1 = the best) other than `who` and `exclude`."""
    seen = 0
    last: tuple[float, Asset | None] = (0.0, None)
    for v, a in repl:
        if a.player_id == who.player_id or a.player_id in exclude:
            continue
        if a.positions & who.positions:
            seen += 1
            last = (v, a)
            if seen == rank:
                return last
    return last


def _best_fa_fpg(board: Board, who: Asset) -> float:
    key = ("best_fa", who.positions)            # the pool doesn't change on a board
    if key not in board._cache:
        k = min_gp(board)
        board._cache[key] = max((a.fpg for a in board.pool if a.status == "FREEAGENT" and not a.out and a.gp >= k
                                 and a.fpg is not None and a.positions & who.positions), default=0.0)
    return board._cache[key]


def protected(board: Board, a: Asset) -> bool:
    """Never dropped: actual-form FP/G PROTECT_MARGIN+ over the best compatible free agent, or too few games this
    season to judge (PROTECT_MIN_GP: a rookie who hasn't debuted, a star back from a long injury); out for the
    season is never protected."""
    if a.out_for_season:
        return False
    if a.fpg is None or a.gp < PROTECT_MIN_GP:
        return True
    return a.fpg >= _best_fa_fpg(board, a) + PROTECT_MARGIN


def over_repl(board: Board, repl, a: Asset, exclude: set[int], rank: int = 1) -> tuple[float, str | None]:
    """(ROS value over the replacement free agent, his name)."""
    if a.out_for_season:
        return 0.0, None
    lvl, who = _level(repl, a, exclude, rank)
    margin = board.per_game.get(a.player_id, 0.0) - lvl
    return max(0.0, margin) * board.ros_games.get(a.player_id, 0), (who.name if who else None)


def forced_drop(board: Board, keep: set[int] = frozenset()) -> Asset | None:
    """The active player a full roster gives up when it must (an activation from IR with no open spot): the lowest
    long-run value (expected FP over the rest of the season) among the unprotected
    ones, never one of `keep`. When every candidate is protected the league still forces a drop: the lowest of
    them all. None only when nobody is left to choose from."""
    cands = [a for a in board.active if a.player_id not in keep]
    free = [a for a in cands if not protected(board, a)]
    return min(free or cands, key=lambda a: (board.ros(a), board.per_game.get(a.player_id, 0.0), a.player_id),
               default=None)


def _outs(active: list[Asset]) -> list[Asset]:
    """The OUT players on the active roster, the longest absence first (who goes to IR)."""
    return sorted((a for a in active if a.out), key=lambda a: (a.out_for_season, a.expected_return or "9999"), reverse=True)


def _ir_fixes(board: Board, healthy_ir: list[Asset], base: float, repl, w_ros: float, drop_cands: int, drop_w: float,
              repl_rank: int) -> list[Move]:
    """The best way back for each healthy player on IR (a swap with an OUT player, an open spot, else the cheapest drop):
    every one uses its own."""
    active = board.active
    ids = {a.player_id for a in active}
    open_spots = max(0, board.active_cap - len(active))
    outs = _outs(active)
    fixes: list[Move] = []
    note = "{} is no longer OUT: the IR roster lock blocks every add until he is activated."
    swap_outs, spots = list(outs), open_spots
    gone: set[int] = set()              # drops already forced by an earlier activation: each needs its own
    for h in healthy_ir:
        if swap_outs:                       # swap: an OUT active player to IR, the healthy one back
            o = swap_outs.pop(0)
            new = (ids - {o.player_id}) | {h.player_id}
            fixes.append(Move("activate_swap", activate=h, to_ir=o, week_gain=board.week_ev(new) - base,
                              ros_weight=w_ros, notes=[note.format(h.name)]))
            continue
        if spots > 0:
            spots -= 1
            fixes.append(Move("activate_drop", activate=h, week_gain=board.week_ev(ids | {h.player_id}) - base,
                              ros_weight=w_ros, notes=[note.format(h.name)]))
            continue
        best = None
        order = [d for d in _drop_order(board, active, repl, {h.player_id}, drop_w, repl_rank)
                 if d.player_id not in gone]
        droppable = [d for d in order if not protected(board, d)][:drop_cands]
        why = [note.format(h.name)]
        if not droppable and (d := forced_drop(board, keep=gone)):
            droppable = [d]
            why.append(f"Every possible drop is protected (well above the free agents); {d.name} has the lowest "
                       "long-run value. A 2-for-1 trade first would free the spot without losing him for nothing.")
        for d in droppable:
            cost, rname = over_repl(board, repl, d, {h.player_id}, repl_rank)
            m = Move("activate_drop", activate=h, drop=d, drop_cost=cost, repl_drop=rname, ros_weight=w_ros, drop_w=drop_w,
                     week_gain=board.week_ev((ids - {d.player_id}) | {h.player_id}) - base,
                     notes=list(why))
            if best is None or m.score > best.score:
                best = m
        if best:
            fixes.append(best)
            gone.add(best.drop.player_id)
    return fixes


def _after(board: Board, fixes: list[Move]) -> Board:
    """The board with these IR moves made."""
    roster = {a.player_id: a for a in board.roster}
    for f in fixes:
        if f.activate:
            roster[f.activate.player_id] = _reslot(f.activate, "BE")
        if f.to_ir:
            roster[f.to_ir.player_id] = _reslot(f.to_ir, "IR")
        if f.drop:
            roster.pop(f.drop.player_id, None)
    return replace(board, roster=list(roster.values()), _cache=board._cache)


def evaluate(board: Board, w_ros: float = ROS_WEIGHTS["normal"], min_score: float = MIN_SCORE,
             add_cands: int = ADD_CANDS, drop_cands: int = DROP_CANDS, drop_w: float = DROP_WEIGHT, repl_rank: int = 1,
             ros_mode: str = ROS_MODE, min_edge: float = MIN_EDGE, only: set[int] | None = None) -> MovesResult:
    """`only`: judge just these free agents (their moves are the ones the full run finds)."""
    active = board.active
    ids = {a.player_id for a in active}
    base = board.week_ev(ids)
    repl = _replacement(board)
    healthy_ir = [a for a in board.on_ir if a.tag is not None and not a.out]     # unknown tag: not judged
    open_ir = max(0, board.ir_slots - len(board.on_ir))
    open_spots = max(0, board.active_cap - len(active))
    outs = _outs(active)

    # healthy-on-IR fixes first (they block adds under ESPN's IR lock)
    fixes = _ir_fixes(board, healthy_ir, base, repl, w_ros, drop_cands, drop_w, repl_rank)

    # add moves, on the roster as it stands after the IR fixes (they come first: the IR lock)
    if fixes:
        board = _after(board, fixes)
        active = board.active
        ids = {a.player_id for a in active}
        base_fixed = board.week_ev(ids)
        open_ir = max(0, board.ir_slots - len(board.on_ir))
        open_spots = max(0, board.active_cap - len(active))
        outs = _outs(active)
    else:
        base_fixed = base
    late = {a.player_id: a.available_from for a in board.pool if a.available_from > board.day}
    week_ev_of = {a.player_id: sum(board.outlooks.get(d, {}).get(a.player_id, _NO).ev for d in board.days
                                   if a.available_from <= d) for a in board.pool}
    by_week = sorted(board.pool, key=lambda a: -week_ev_of[a.player_id])[:add_cands]
    by_ros = sorted(board.pool, key=lambda a: -board.per_game.get(a.player_id, 0.0))[:ROS_CANDS]
    cands = list({a.player_id: a for a in by_week + by_ros}.values()) if only is None else \
        [a for a in board.pool if a.player_id in only]
    drops = _drop_order(board, active, repl, set(), drop_w, repl_rank)
    out: list[Move] = []
    for a in cands:
        games = sum(1 for d in board.days if a.available_from <= d
                    and board.outlooks.get(d, {}).get(a.player_id, _NO).game is not None)
        ros_a, rname_a = over_repl(board, repl, a, set(), repl_rank)
        options: list[Move] = []
        if open_spots > 0:
            options.append(Move("add", add=a))
        elif outs and open_ir > 0:
            options.append(Move("ir_add", add=a, to_ir=outs[0]))
        else:
            for d in drops[:drop_cands]:
                if protected(board, d):
                    continue
                if min_edge and not d.out_for_season and (board.per_game.get(a.player_id, 0.0)
                                                          - board.per_game.get(d.player_id, 0.0)) < min_edge:
                    continue
                cost, rname = over_repl(board, repl, d, {a.player_id}, repl_rank)
                options.append(Move("add_drop", add=a, drop=d, drop_cost=cost, repl_drop=rname))
                if ros_mode == "direct":       # the slot's ROS change: the add's value minus the drop's, both raw
                    diff = board.ros(a) - board.ros(d)
                    options[-1].drop_cost, options[-1].repl_drop = max(0.0, -diff), None
                    options[-1].ros_direct = max(0.0, diff)
        best = None
        for m in options:
            leave = {x.player_id for x in (m.drop, m.to_ir) if x}
            until = {m.drop.player_id: a.available_from} if m.drop and a.available_from > board.day else None
            m.week_gain = board.week_ev((ids - leave) | {a.player_id}, late, until) - base_fixed
            m.ros_add, m.repl_add, m.ros_weight, m.add_games, m.drop_w = ros_a, rname_a, w_ros, games, drop_w
            if m.ros_direct is not None:
                m.ros_add, m.repl_add = m.ros_direct, None
            if best is None or m.score > best.score:
                best = m
        if best:
            out.append(best)
    out.sort(key=lambda m: -m.score)
    return MovesResult([m for m in out if m.score > min_score], fixes, healthy_ir, out, base)


def when_cleared(board: Board, w_ros: float = ROS_WEIGHTS["normal"], table: StreakTable | None = None) -> list[Move]:
    """For each player still OUT on IR (not for the season), the earliest return first: the move that brings him back once
    ESPN clears him, on the roster the moves before it leave and over the matchup days from his expected return. With
    `table`, he plays those days at the rate of a player just cleared (today's outlooks still have him OUT). A plan to
    know ahead of time, not a move for now: an OUT player may stay on IR."""
    repl = _replacement(board)

    def cleared(b: Board, a: Asset) -> Board:
        b = replace(b, days=[d for d in b.days if d >= (a.expected_return or "")], _cache={})
        if table is None:
            return b
        av = p_plays(table, 0, a.fpg or 0.0, "ACTIVE")
        looks = {d: day | {a.player_id: replace(day[a.player_id], avail=av)} if a.player_id in day else day
                 for d, day in b.outlooks.items()}
        return replace(b, outlooks=looks, _cache={})

    def fix(b: Board, who: list[Asset]) -> list[Move]:
        return _ir_fixes(b, who, b.week_ev({x.player_id for x in b.active}), repl, w_ros, DROP_CANDS, DROP_WEIGHT, 1)

    healthy = [a for a in board.on_ir if a.tag is not None and not a.out]
    hurt = sorted((a for a in board.on_ir if a.out and not a.out_for_season), key=lambda a: a.expected_return or "9999")
    if healthy and hurt:
        board = _after(board, fix(board, healthy))
    out: list[Move] = []
    for a in hurt:
        found = fix(cleared(board, a), [replace(a, tag="ACTIVE")])
        out += found
        board = _after(board, found)
    return out


_NO = Outlook(0, None, None, None, None)


def _reslot(a: Asset, slot: str) -> Asset:
    return replace(a, slot=slot)


def _drop_order(board: Board, active: list[Asset], repl, exclude: set[int], drop_w: float = DROP_WEIGHT,
                repl_rank: int = 1) -> list[Asset]:
    """Active players, cheapest to drop first: ROS loss at full weight + their share of this week's lineup."""
    ids = {a.player_id for a in active}
    base = board.week_ev(ids)
    keyed = []
    for d in active:
        cost, _ = over_repl(board, repl, d, exclude, repl_rank)
        keyed.append((drop_w * cost + (base - board.week_ev(ids - {d.player_id})), d))
    return [d for _, d in sorted(keyed, key=lambda x: x[0])]


# ---------------- building a board from the history ----------------

def per_game_value(o: Outlook | None, table: StreakTable, a: Asset) -> float:
    """Long-run expected FP per team game: projected FP if he plays x long-run P(plays).
    P(plays) long-run = the streak table's rate for a player who played his last game (his availability over a
    season). An absence streak without an injury tag lowers it only for fringe players (FP/G tier below 15: a DNP
    is a coach's decision and tends to last); a fantasy-relevant player on a streak is injured and comes back (his
    THIS-week games already carry the streak's P(plays) through the outlook). A free agent keeps his streak rate
    whatever his tier (adding an injured player is the risk; dropping one is covered by the protected rule). OUT
    with a return date: the ROS game count starts at the return (fill_board)."""
    from engine.availability import TIERS
    if o is None or o.pred is None or a.out_for_season:
        return 0.0
    fpg = a.fpg or o.pred.fp
    p = table.rate(0, fpg)
    fringe = fpg < TIERS[0] or a.status != "ROSTER"     # a free agent on a streak: unknown injury, keep the risk
    injury = o.avail is not None and o.avail.source != "report:UNLISTED" \
        and o.avail.source.startswith(("tag:", "back from", "news:", "report:"))        # about his next game(s) only
    if fringe and o.avail is not None and not injury and o.avail.p < p:
        p = o.avail.p
    return p * o.pred.fp


def ros_game_dates(sched_dates: list[str], after: str, until: str | None, back: str | None) -> tuple[str, ...]:
    """Team game days after `after` (the matchup's last day) up to `until`, from `back` (return date) on."""
    start = max(after, (date.fromisoformat(back) - timedelta(days=1)).isoformat()) if back else after
    return tuple(d for d in sched_dates if d > start and (until is None or d <= until))


def _back_date(a: Asset, tag_date: str | None, table: StreakTable | None = None, sched: tuple[str, ...] = (),
               streak: int = 0) -> str | None:
    """When an OUT player's games start to count. With an absence curve: the return date (the earliest one; tomorrow
    when there is none) moved on by the games of `sched` (his team's, from the stats cut-off to the horizon) an absence like
    his still costs after it (StreakTable.games_lost). Without: the return date, else the default absence."""
    if not a.out:
        return None
    if table is not None and table.ahead and tag_date:
        first = max(a.expected_return or "", (date.fromisoformat(tag_date) + timedelta(days=1)).isoformat())
        after = [d for d in sched if d >= first]
        if not after:
            return first
        lost = round(table.games_lost(max(1, streak + len(sched) - len(after)), a.fpg or 0.0, len(after)))
        return after[lost] if lost < len(after) else (date.fromisoformat(after[-1]) + timedelta(days=1)).isoformat()
    if a.expected_return or not tag_date:
        return a.expected_return
    from engine.availability import DEFAULT_OUT_DAYS
    return (date.fromisoformat(tag_date) + timedelta(days=DEFAULT_OUT_DAYS)).isoformat()


def ros_dates(hist, view, season: int, team: int | None, a: Asset, last: str, until: str | None, tag_date: str | None,
              table: StreakTable | None) -> tuple[str, ...]:
    """His game days after `last` (the matchup's last day) through `until`, from the day he is expected back."""
    from engine.availability import absence_streak
    if not team or a.out_for_season:
        return ()
    sched = tuple(tg.date for tg in hist.team_sched.get((season, team), ()))
    ahead = tuple(d for d in sched if d > view.through and (until is None or d <= until)) if a.out else ()
    streak = absence_streak(view, a.player_id, season, team)[0] if a.out else 0
    return ros_game_dates(sched, last, until, _back_date(a, tag_date, table, ahead, streak))


def game_dates(hist, view, season: int, day: str, last: str, players: list[Asset], teams: dict, until: str | None,
               tag_date: str | None = None, table: StreakTable | None = None) -> dict[int, tuple[str, ...]]:
    """Each player's game days after `last` (the matchup's last day), as `fill_board` counts them for ROS."""
    from engine.lineup import team_on
    return {a.player_id: ros_dates(hist, view, season, teams.get(a.player_id) or team_on(view, hist, a.player_id, season, day),
                                   a, last, until, tag_date, table) for a in players}


def fill_board(hist, view, model, table: StreakTable, season: int, day: str, days: list[str], slots,
               roster: list[Asset], pool: list[Asset], active_cap: int, ir_slots: int,
               tags: dict | None = None, returns: dict | None = None, teams: dict | None = None,
               tag_date: str | None = None, cleared: set | None = None, period_of: dict | None = None,
               ros_until: str | None = None, floor_w: float = FLOOR_W, form_cap: bool = FORM_CAP,
               ros_team_out: bool = True, news: dict[str, dict[int, str]] | None = None) -> Board:
    """Outlooks for every remaining matchup day (engine/lineup.day_outlook: stats through `view.through`), each
    player's long-run per-game value and his team's games after the matchup. Shared by the live plan and the replay.
    `news` = day -> news tags (engine/news_tags.day_tags); a day it doesn't have reads the injury tags."""
    from engine.lineup import day_outlook, team_on
    news = news or {}
    tags, returns, teams, period_of = tags or {}, returns or {}, dict(teams or {}), period_of or {}
    everyone = roster + pool
    ids = [a.player_id for a in everyone]
    outlooks = {d: day_outlook(hist, view, model, table, ids, season, d, period_of.get(d), tags, returns, teams,
                               tag_date or day, cleared, news=news.get(d)) for d in days}
    per_game, ros_games, ros_days = {}, {}, {}
    last = days[-1] if days else day
    for a in everyone:
        pid = a.player_id
        team = teams.get(pid) or team_on(view, hist, pid, season, day)
        sched = [tg.date for tg in hist.team_sched.get((season, team), ())] if team else []
        first = next((d for d in days if outlooks[d][pid].game is not None), None) \
            or next((d for d in sched if d > last), None)       # no game left this matchup: his next team game
        if first:
            ros_days.setdefault(first, []).append(pid)
        ros_games[pid] = len(ros_dates(hist, view, season, team, a, last, ros_until, tag_date or day, table))
    # per-game value from his first game's projection (teammates' known absences included: they tend to last
    # weeks; leaving them out cost -60 FP/team-week in the replay)
    by_id = {a.player_id: a for a in everyone}
    for d, pids in ros_days.items():
        looks = {pid: outlooks[d][pid] for pid in pids} if d in outlooks and ros_team_out else day_outlook(
            hist, view, model, table, pids, season, d, period_of.get(d), tags, returns, teams, tag_date or day,
            cleared, team_out=ros_team_out, news=news.get(d))
        for pid in pids:
            a = by_id[pid]
            v = per_game_value(looks[pid], table, a)
            if form_cap and a.status != "ROSTER" and a.fpg is not None and looks[pid].pred is not None:
                v = min(v, v * a.fpg / looks[pid].pred.fp) if looks[pid].pred.fp > 0 else v
            per_game[pid] = v
    return Board(day, list(days), tuple(slots), roster, pool, outlooks, per_game, ros_games, active_cap, ir_slots,
                 floor_w)


# ---------------- proposals ----------------

def proposal(m: Move, period: int, closes_at: datetime | None, via_waivers: bool = False, clears: datetime | None = None,
             acq: tuple[int, int] | None = None, unverified: list[str] | None = None):
    """The move as a Proposal (core/proposal.py contract)."""
    from core.proposal import Proposal
    stamp = {"period": period, "closes_at": closes_at.isoformat(timespec="minutes") if closes_at else None}
    w = f"{m.week_gain:+.1f} FP this matchup (lineup-aware: best lineup each day with vs without the move)"
    ros = (f"ROS over replacement: add +{m.ros_add:.0f} FP (at weight {m.ros_weight:.2f})"
           + (f", drop -{m.drop_cost:.0f} FP (at full weight)" if m.drop else ""))
    checks = [f"P(plays) from unverified tag priors: {', '.join(unverified)}"] if unverified else []
    checks += m.notes
    acq_txt = f" Uses 1 of {acq[1] - acq[0]} acquisitions left this matchup." if acq else ""
    tip = f" Do it before {closes_at:%a %b %d %H:%M}." if closes_at else ""
    if m.kind in ("add_drop", "add", "ir_add"):
        a = m.add
        move = {"add": a.name, "add_id": a.player_id, "via": "waivers" if via_waivers else "free_agent", **stamp}
        if m.drop:
            move |= {"drop": m.drop.name, "drop_id": m.drop.player_id}
            give = (f"{m.drop.name} ({m.drop.fpg or 0:.1f} FP/G season); ROS cost {m.drop_cost:.0f} FP over "
                    f"replacement ({m.repl_drop or 'none'}).")
            title = f"ADD {a.name}, DROP {m.drop.name}"
        elif m.to_ir:
            move |= {"to_ir": m.to_ir.name, "to_ir_id": m.to_ir.player_id, "action": "ir_add"}
            give = f"Nothing: {m.to_ir.name} is OUT and moves to IR (IR before any drop)."
            title = f"IR {m.to_ir.name}, ADD {a.name}"
        else:
            give = "Nothing: open roster spot."
            title = f"ADD {a.name}"
        how = (f"Waiver claim (processes {clears:%a %b %d %H:%M})." if via_waivers and clears
               else "Free-agent add (immediate).") + tip + acq_txt
        if m.to_ir:
            how = f"Move {m.to_ir.name} to IR first, then add {a.name}. " + how
        kind = "ir" if m.kind == "ir_add" else "add_drop"
        return Proposal(kind=kind, move=move, title=title,
                        why=f"{a.name}: {m.add_games} usable games left this matchup, {a.fpg or 0:.1f} FP/G season. "
                            f"{w}. {ros}. Score {m.score:+.1f}.",
                        week_fp=round(m.week_gain, 1), ros_fp=round(m.ros_fp), give_up=give, closes_at=closes_at,
                        how=how, checks=checks)
    h = m.activate
    if m.kind == "activate_swap" and m.to_ir:
        move = {"action": "activate_swap", "activate": h.name, "activate_id": h.player_id,
                "to_ir": m.to_ir.name, "to_ir_id": m.to_ir.player_id, **stamp}
        title, give = f"ACTIVATE {h.name} from IR, IR {m.to_ir.name}", f"Nothing: {m.to_ir.name} is OUT."
        how = f"Move {m.to_ir.name} to IR and {h.name} IR -> bench (swap)." + tip
    elif m.drop is None:
        move = {"action": "activate", "activate": h.name, "activate_id": h.player_id, **stamp}
        title, give, how = f"ACTIVATE {h.name} from IR", "Nothing: open roster spot.", f"Move {h.name} IR -> bench." + tip
    else:
        move = {"action": "activate_drop", "activate": h.name, "activate_id": h.player_id,
                "drop": m.drop.name, "drop_id": m.drop.player_id, **stamp}
        title = f"ACTIVATE {h.name} from IR, DROP {m.drop.name}"
        give = f"{m.drop.name}; ROS cost {m.drop_cost:.0f} FP over replacement ({m.repl_drop or 'none'})."
        how = f"Drop {m.drop.name} first (frees the active spot), then move {h.name} IR -> bench." + tip
    return Proposal(kind="ir", move=move, title=title,
                    why=f"{h.name} is on IR but no longer OUT: with the IR roster lock no add can go through until "
                        f"he is activated. {w}.",
                    week_fp=round(m.week_gain, 1), ros_fp=round(-m.drop_cost), give_up=give, closes_at=closes_at,
                    how=how, checks=checks)


# ---------------- the live plan ----------------

POOL_FETCH = 150           # free agents + waiver players read from ESPN (by % rostered)
POOL_MIN_GP = 3            # games this season a free agent needs to be considered (the replay's pool rule)
SHOW = 3                   # add proposals per run
FORM_GAP = 0.20            # flag a projection this far from his actual season form


@dataclass
class MovesPlan:
    """The engine's add/drop and IR moves for the decision window's day (read-only: proposals only)."""
    target_period: int
    day: str
    days: list[str]
    stats_through: str
    closes_at: datetime | None
    board: Board
    result: MovesResult
    ros_w: float
    ros_label: str
    acq: tuple[int, int] | None                    # (used, limit) this matchup
    waiver_clears: dict[int, datetime]
    unverified: list[str]
    matchup: int = 0                               # the matchup `days` and `acq` belong to

    def proposals(self, show: int = SHOW) -> list:
        out = [proposal(m, self.target_period, self.closes_at, unverified=self._unver(m)) for m in self.result.ir_fixes]
        for p, m in zip(out, self.result.ir_fixes):
            p.checks += [self.form_line(x, tag) for x, tag in ((m.activate, "Activate"), (m.drop, "Drop")) if x]
        if self.acq and self.acq[0] >= self.acq[1]:
            return out
        blocked = bool(self.result.healthy_on_ir)
        for m in self.result.moves[:show]:
            clears = self.waiver_clears.get(m.add.player_id)
            p = proposal(m, self.target_period, clears or self.closes_at, via_waivers=clears is not None,
                         clears=clears, acq=self.acq, unverified=self._unver(m))
            if blocked:
                p.checks.insert(0, "IR lock: do the IR fix above first, or this add can't go through.")
            p.checks += [self.form_line(x, tag) for x, tag in ((m.add, "Add"), (m.drop, "Drop")) if x]
            p.checks.append(f"ROS weight {self.ros_w:.2f}: {self.ros_label}.")
            out.append(p)
        return out

    def form_line(self, a: Asset, tag: str) -> str:
        """Actual form next to the projection (a move must hold on actual form, not on the projection alone)."""
        o = next((self.board.outlooks[d][a.player_id] for d in self.days
                  if self.board.outlooks[d][a.player_id].game is not None), None)
        if o is None or o.pred is None or a.fpg is None:
            return f"[{tag}] {a.name}: no game left this matchup or no games this season to compare."
        gap = (o.pred.fp - a.fpg) / a.fpg if a.fpg else 0.0
        warn = (f" Projection {'above' if gap > 0 else 'below'} his season by {abs(gap):.0%}: minutes trend or "
                "teammates out; confirm the role with news.") if abs(gap) > FORM_GAP else ""
        return (f"[{tag}] {a.name}: {a.fpg:.1f} FP/G season over {a.gp} games; projected {o.pred.fp:.1f} if he "
                f"plays, P(plays) {o.p:.2f} ({o.avail.source if o.avail else '-'}).{warn}")

    def _unver(self, m: Move) -> list[str]:
        who = {x.name for x in (m.add, m.drop, m.to_ir, m.activate) if x}
        return [n for n in self.unverified if n in who]


def fetch_pool(league, size: int = POOL_FETCH) -> list[tuple]:
    """(espn_api Player with schedule, FREEAGENT | WAIVERS, waiver clear time) for the best `size` by % rostered."""
    import json as _json

    from espn_api.basketball.player import Player
    data = league.espn_request.league_get(
        params={"view": "kona_player_info", "scoringPeriodId": league.scoringPeriodId},
        headers={"x-fantasy-filter": _json.dumps({"players": {
            "filterStatus": {"value": ["FREEAGENT", "WAIVERS"]}, "limit": size,
            "sortPercOwned": {"sortPriority": 1, "sortAsc": False}}})})
    out = []
    for entry in data["players"]:
        clears = entry.get("waiverProcessDate")
        out.append((Player(entry, league.year, league.pro_schedule), entry.get("status", "FREEAGENT"),
                    datetime.fromtimestamp(clears / 1000) if clears else None))
    return out


def acquisitions(league, team, matchup: int | None = None) -> tuple[int, int] | None:
    """(used, limit) this matchup (or `matchup`), from ESPN (limit per period x the matchup's days when ESPN sets it per
    period). ESPN charges an add to the matchup of the day it counts from."""
    from core.league_settings import current
    from core.schedule import matchup_calendar
    s, matchup = current(), matchup or league.currentMatchupPeriod
    if s.acq_limit is None:
        return None
    raw = next(t for t in league.espn_request.league_get(params={"view": "mTeam"})["teams"] if t["id"] == team.team_id)
    used = int(raw.get("transactionCounter", {}).get("matchupAcquisitionTotals", {})
               .get(str(matchup), 0))
    if not s.acq_per_period:
        return used, int(s.acq_limit)
    cal = matchup_calendar(league)
    days = cal.days(matchup) if cal and cal.verified else 7
    return used, int(round(s.acq_limit * (days or 7)))


@dataclass
class LiveBoard:
    """A Board on ESPN's live rosters and free agents, and what it was built from (moves and trades share it)."""
    board: Board
    hist: object
    season: int
    day: str
    days: list[str]
    through: str
    waiver_clears: dict[int, datetime]
    unverified: list[str]                          # players whose P(plays) comes from an unverified tag prior
    dates: dict[int, tuple[str, ...]]              # his game days after the matchup, from his return date
    refill: object                                 # model -> the same Board on another projection


def live_board(con, league, players: list, win, hist=None, model=None, table: StreakTable | None = None, pool_raw=None,
               through_final: bool = False, headlines=None, now: datetime | None = None) -> LiveBoard:
    """`players` (espn_api players: a roster, or every roster) and the free-agent pool on the engine's outlook for
    `win.target_period` (core.timing.roster_window) and the rest of its matchup: stats through
    `win.stats_final_through`, ESPN's live tags, the latest recorded return dates. `through_final` counts games up to
    the league's last scoring period instead of the NBA season's end. `headlines` (engine/news_tags.NewsTags) as of `now`
    sets P(plays) for each day it says something about, and the return date of a player ESPN gives none for; ESPN's own
    tag stays the one that decides IR eligibility."""
    from core.league_settings import current
    from core.schedule import period_date, periods_from
    from engine.history import History
    from engine.lineup import _pro_team_id, final_day, warm
    from engine.projection import Projection

    s = current()
    hist = hist or History.load(con, s.scoring)
    season = max(hist.seasons)
    pday = {p: d for p, d in con.execute("SELECT period, date FROM periods WHERE season = ?", (season,))}
    day = pday[win.target_period]
    view = hist.view(final_day(pday, win.stats_final_through, day))
    model = model or warm(Projection(), hist, view.through)
    table = table or StreakTable.fit(hist, tuple(x for x in hist.seasons if x < season))
    periods = periods_from(league, win.target_period, period_date(league, league.scoringPeriodId))
    days = [pday[p] for p in periods if p in pday]
    starting = set(s.starter_slots)

    snap = con.execute("SELECT snap_id FROM snapshots WHERE season = ? AND kind IN ('pre_lock', 'post_final') "
                       "ORDER BY taken_at DESC LIMIT 1", (season,)).fetchone()
    rets, ofs = {}, set()
    if snap:
        for pid, ret, o in con.execute("SELECT player_id, expected_return, out_for_season FROM player_status "
                                       "WHERE snap_id = ?", (snap[0],)):
            if ret:
                rets[pid] = ret[:10]
            if o:
                ofs.add(pid)
    news = None
    if headlines is not None:
        when = now or datetime.now()
        news, rets = {d: headlines.day_tags(d, when) for d in days}, {**headlines.returns(when), **rets}

    def form(pid):
        gs = view.games(pid, season)
        return (sum(g.fp for g in gs) / len(gs) if gs else None), len(gs)

    def asset(p, slot, status, avail_from):
        fpg, gp = form(p.playerId)
        tag = p.injuryStatus or "ACTIVE"
        return Asset(p.playerId, p.name, frozenset(x for x in p.eligibleSlots if x in starting), slot, status,
                     avail_from, tag, p.playerId in ofs, rets.get(p.playerId), fpg, gp)

    roster = [asset(p, p.lineupSlot, "ROSTER", day) for p in players]
    clears_at: dict[int, datetime] = {}
    pool = []
    pool_raw = pool_raw if pool_raw is not None else fetch_pool(league)
    for p, status, clears in pool_raw:
        avail = day
        if status == "WAIVERS" and clears:
            clears_at[p.playerId] = clears
            cd = clears.date().isoformat()
            avail = max(day, cd if clears.hour < 12 else (clears.date() + timedelta(days=1)).isoformat())
        a = asset(p, "FA", status, avail)
        if a.gp >= POOL_MIN_GP:             # as in the replay: a free agent needs games this season to be valued
            pool.append(a)
    teams = {p.playerId: t for p in list(players) + [x for x, _, _ in pool_raw] if (t := _pro_team_id(p))}
    tags = {a.player_id: a.tag for a in roster + pool}
    since = (datetime.fromisoformat(day) - timedelta(days=14)).isoformat()
    hurt = {r[0] for r in con.execute("SELECT DISTINCT player_id FROM status_events WHERE at >= ? AND new_status "
                                      "IS NOT NULL AND new_status NOT IN ('ACTIVE', '')", (since,))}
    cleared = {pid for pid, t in tags.items() if t == "ACTIVE" and pid in hurt}
    tag_date = pday.get(league.scoringPeriodId, day)
    until = pday.get(s.final_period) if through_final and s.final_period else None

    def refill(m) -> Board:
        return fill_board(hist, view, m, table, season, day, days, s.starter_slots, roster, pool, s.active_cap, s.ir_slots,
                          tags, rets, teams, tag_date, cleared, {d: p for p, d in pday.items()}, until, news=news)

    board = refill(model)
    unver = []
    for a in roster + pool:
        o = next((board.outlooks[d][a.player_id] for d in days if board.outlooks[d][a.player_id].game), None)
        if o and o.avail and not o.avail.verified and o.avail.p < 0.97:
            unver.append(a.name)
    dates = game_dates(hist, view, season, day, days[-1] if days else day, roster + pool, teams, until, tag_date, table)
    return LiveBoard(board, hist, season, day, days, view.through, clears_at, unver, dates, refill)


def plan_live(con, league, team, win, now: datetime, hist=None, model=None, table: StreakTable | None = None,
              pool_raw=None, headlines=None, only: set[int] | None = None) -> MovesPlan:
    """Add/drop and IR moves for `win.target_period` (core.timing.roster_window) over the rest of its matchup, from
    the store's history (stats through `win.stats_final_through`), ESPN's live roster, free-agent pool, standings
    and acquisitions, the latest recorded return dates, and the news (`headlines`, see `live_board`). `only`: judge
    just these free agents (player ids). Nothing is written to ESPN."""
    from core.league_settings import current
    from core.schedule import matchup_of
    s, matchup = current(), matchup_of(league, win.target_period)
    lb = live_board(con, league, list(team.roster), win, hist, model, table, pool_raw, headlines=headlines, now=now)
    pts = {}
    for t in league.teams:
        pts[t.team_id] = t.wins + 0.5 * getattr(t, "ties", 0)
    played = max(1, league.currentMatchupPeriod - 1)
    me = next((t for t in league.teams if t.team_id == team.team_id), team)
    per_week = max(1.0, (me.wins + me.losses + getattr(me, "ties", 0)) / played)
    weeks_left = max(0, s.regular_matchups - played) if s.regular_matchups else None
    w, label = ros_weight(pts, team.team_id, s.playoff_teams, per_week, weeks_left, s.before_deadline(now))
    acq = acquisitions(league, team, matchup)
    return MovesPlan(win.target_period, lb.day, lb.days, lb.through, win.closes_at, lb.board, evaluate(lb.board, w, only=only), w, label,
                     acq, lb.waiver_clears, lb.unverified, matchup)
