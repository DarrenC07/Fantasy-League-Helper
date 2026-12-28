"""Trades on the engine's outlook (phase F of the engine rebuild). Read-only: values and suggests, never sends an offer.

Both sides are valued by the same code on the same outlook (engine/moves.fill_board: P(plays) x projected FP per
game), in two ways:
- VOR, the neutral measure FAIRNESS is judged on: per-game value over the best compatible free agent x the games he
  has left through the fantasy final (this matchup included, from the return date when he is OUT). A trade is fair
  when the two packages are within FAIR_GAP (or FAIR_GAP_MIN FP) on the projection and again on actual season form,
  and when a roster cut the trade forces doesn't push either side past that same allowance. Lopsided trades are
  refused in EITHER direction.
- Lineup gain, what the trade does for one team: best-lineup expected FP every remaining day with the trade minus
  without it (the league's slots from ESPN). A roster over the cap cuts the player its lineup misses least; an
  open spot is filled by a free agent, so the side of a 2-for-1 that gets fewer players is paid for the spot and the
  side that gets more pays for the cut. An injured player takes an IR slot when one is open. With and without the
  trade, each side may also swap the player it misses least for the free agent who helps its lineup most: a hole the
  wire fills for free is not a gain from the trade.

Never on projection alone: both sides' gains are computed a second time with every player at his actual season average
(the `form` board), and a suggestion must clear our bar and the other side's floor on both.

Acceptance: the other manager doesn't see our outlook. `seen_value` is what ESPN shows him: the season average,
leaning on the player's name (ESPN's preseason projection) while few games are played. The index is what he gets minus
what he gives on that scale, as a share of the best player in the deal: players are compared one for one, best first,
and an extra player counts for what he adds over the free agents he sees. Asking for his best player costs
BEST_PENALTY unless he gets a better-looking one back. These sizes are judgement calls: refused offers aren't
recorded, so they can't be fitted (engine/trade_replay.py shows where the league's own trades landed on the index).

Pure functions of a `Market`; `plan_live` builds it from ESPN, the replay from the store.
"""
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import combinations

import numpy as np
from scipy.optimize import linear_sum_assignment

from engine.moves import BASE_POSITIONS, Asset, Board, _level, _replacement, _reslot, protected

FAIR_GAP = 0.15            # VOR gap allowed, as a share of the bigger package ...
FAIR_GAP_MIN = 60.0        # ... or this many FP (below it the gap is noise)
MIN_GAIN = 40.0            # lineup gain (FP through the fantasy final) a suggestion must give us, on projection AND form
THEIR_MIN = -20.0          # a suggestion may cost the other lineup at most this, on projection AND form
MIN_PIECE = 40.0           # suggestions: VOR of every player in the deal (no throw-ins)
MIN_GP = 5                 # suggestions: games played this season (fewer: the value rests on the projection)
MIN_P = 0.5                # suggestions: P(plays) in his next game (an injured player's value rests on a return date)
NAME_GAMES = 12.0          # games played at which the season average and the name weigh the same
BEST_PENALTY = 0.15        # asking for a team's best player without giving back a better-looking one
ACCEPT_MIN, ACCEPT_LIKELY = -0.10, 0.05        # index below: "unlikely" (never suggested); above: "likely"
SUGGEST, PER_TEAM = 5, 2
SPARES = 4                  # lowest-VOR players compared when a roster must give one up


def seen_value(avg: float | None, gp: int, name: float | None) -> float:
    """FP per game as another manager reads the player: ESPN's season average, leaning on the name (ESPN's preseason
    projection) while the sample is small."""
    if avg is None or name is None:
        return float(avg if avg is not None else name or 0.0)
    w = NAME_GAMES / (NAME_GAMES + gp)
    return w * name + (1 - w) * avg


class _Lineups:
    """Best-lineup expected FP of any set of players on one board, per remaining day. Each day keeps the players with a
    game as a bit mask, so a set's playing players are one AND, and the solved lineups are cached by that mask."""

    def __init__(self, board: Board, dates: dict[int, tuple[str, ...]], elig: dict[int, np.ndarray]):
        pids = list(elig)
        self.ix = {p: i for i, p in enumerate(pids)}
        fits = np.array([elig[p] for p in pids])
        self.days: list[tuple[int, np.ndarray, dict]] = []      # (who plays, value by player and slot, solved lineups)
        for d in board.days:                                    # this matchup: each day its own values
            evs = {p: o.ev for p, o in board.outlooks.get(d, {}).items() if o.game is not None and o.ev > 0 and p in self.ix}
            vals = np.zeros(len(pids))
            for p, v in evs.items():
                vals[self.ix[p]] = v
            self.days.append((sum(1 << self.ix[p] for p in evs), -vals[:, None] * fits, {}))
        by_day: dict[str, int] = {}                             # after it: one value per player, days differ in who plays
        for p, i in self.ix.items():
            if board.per_game.get(p, 0.0) > 0:
                for d in dates.get(p, ()):
                    by_day[d] = by_day.get(d, 0) | 1 << i
        self.later = Counter(by_day.values())
        self.later_cost, self._later = -np.array([board.per_game.get(p, 0.0) for p in pids])[:, None] * fits, {}

    def _best(self, key: int, idx: list[int], cost: np.ndarray, cache: dict) -> float:
        if key not in cache:
            c = cost[[i for i in idx if key >> i & 1]]
            cache[key] = float(-c[linear_sum_assignment(c)].sum()) if len(c) else 0.0
        return cache[key]

    def totals(self, ids) -> tuple[float, float]:
        """(rest of this matchup, after it through the fantasy final)."""
        idx = [self.ix[p] for p in ids]
        mask = sum(1 << i for i in idx)
        week = sum(self._best(plays & mask, idx, cost, cache) for plays, cost, cache in self.days)
        cost, cache = self.later_cost, self._later
        return week, sum(n * self._best(plays & mask, idx, cost, cache) for plays, n in self.later.items())


@dataclass
class Market:
    """Every team's roster and the free agents, valued on one outlook."""
    board: Board                              # roster = every rostered player; projection
    form: Board                               # the same with each player at his actual season average
    teams: dict[int, list[Asset]]
    dates: dict[int, tuple[str, ...]]         # his game days after this matchup through the final (from his return)
    seen: dict[int, float]                    # FP per game as the other manager reads it (seen_value)
    _seen_fa: list = field(default_factory=list, repr=False)
    _by_id: dict = field(default_factory=dict, repr=False)
    _vor: dict = field(default_factory=dict, repr=False)        # (player, on form?) -> VOR
    _base: dict = field(default_factory=dict, repr=False)

    def __post_init__(self):
        slots = self.board.slots
        self._by_id = {a.player_id: a for a in self.board.pool} | {a.player_id: a for r in self.teams.values() for a in r}
        elig = {pid: np.array([s in a.eligible for s in slots], dtype=float) for pid, a in self._by_id.items()}
        self.lineups, self.form_lineups = _Lineups(self.board, self.dates, elig), _Lineups(self.form, self.dates, elig)
        self.repl, self.form_repl = _replacement(self.board), _replacement(self.form)
        self.wire = list({a.player_id: a for pos in BASE_POSITIONS
                          if (a := next((x for _, x in self.repl if pos in x.positions), None))}.values())
        self._seen_fa = sorted(((self.seen.get(a.player_id, 0.0), a) for _, a in self.repl), key=lambda x: -x[0])

    def asset(self, pid: int) -> Asset:
        return self._by_id[pid]

    def games_left(self, a: Asset) -> int:
        """Games through the fantasy final he is available for (this matchup's from its outlooks)."""
        if a.out_for_season:
            return 0
        looks = (self.board.outlooks.get(d, {}).get(a.player_id) for d in self.board.days)
        return sum(1 for o in looks if o is not None and o.game is not None and o.p > 0) \
            + len(self.dates.get(a.player_id, ()))

    def vor(self, a: Asset, form: bool = False) -> float:
        """Season value over the best compatible free agent, on the projection or on actual season form."""
        key = (a.player_id, form)
        if key not in self._vor:
            board, repl = (self.form, self.form_repl) if form else (self.board, self.repl)
            margin = board.per_game.get(a.player_id, 0.0) - _level(repl, a, set())[0]
            self._vor[key] = max(0.0, margin) * self.games_left(a)
        return self._vor[key]

    def over_wire(self, a: Asset) -> float:
        """What the other manager sees in him over the best compatible free agent he sees."""
        return max(0.0, self.seen.get(a.player_id, 0.0) - _level(self._seen_fa, a, set())[0])

    def spare(self, active: list[Asset], keep: frozenset, ids: set[int]) -> Asset | None:
        """The active player to give up: of the SPARES lowest VOR among the unprotected (never one of `keep`; everyone
        when all are protected), the one the best lineup of `ids` misses least."""
        cands = [a for a in active if a.player_id not in keep]
        free = [a for a in cands if not protected(self.board, a)] or cands
        few = sorted(free, key=lambda a: (self.vor(a), self.board.ros(a), a.player_id))[:SPARES]
        return max(few, key=lambda a: round(sum(self.lineups.totals(ids - {a.player_id})), 6), default=None)

    def settle(self, roster: list[Asset], keep: frozenset = frozenset()) -> tuple[list[Asset], list[Asset], int]:
        """(roster, cuts, open active spots) once it fits the league: injured players on IR stay there, incoming
        ones (`keep`) take an open IR slot, a healthy player on IR needs an active spot, and a roster over the cap
        moves an OUT player to IR when it can, else cuts its `spare` (never an incoming player)."""
        b = self.board
        stays = [a for a in roster if a.slot == "IR" and (a.tag is None or a.out)]
        ir = [a for a in stays if a.player_id not in keep]
        act = [_reslot(a, "BE") for a in roster if a not in stays and a.player_id not in keep]
        for a in (x for x in roster if x.player_id in keep):
            if (a in stays or a.out) and len(ir) < b.ir_slots:
                ir.append(_reslot(a, "IR"))
            else:
                act.append(_reslot(a, "BE"))
        cuts = []
        while len(act) > b.active_cap:
            hurt = next((a for a in act if a.out), None) if len(ir) < b.ir_slots else None
            if hurt:
                act.remove(hurt)
                ir.append(_reslot(hurt, "IR"))
                continue
            d = self.spare(act, keep, {a.player_id for a in act + ir})
            if d is None:
                break
            act.remove(d)
            cuts.append(self.asset(d.player_id))
        return act + ir, cuts, max(0, b.active_cap - len(act))

    def fielded(self, roster: list[Asset], keep: frozenset = frozenset()) -> tuple[frozenset, list[Asset], int]:
        """(player ids, cuts, open spots) of a settled roster with what the wire adds: each open spot takes the free
        agent who helps the lineup most (the best at some position), then the unprotected player it misses least is
        swapped for one if that helps."""
        roster, cuts, spots = self.settle(roster, keep)
        ids = {a.player_id for a in roster}
        val = lambda s: sum(self.lineups.totals(s))         # noqa: E731
        for _ in range(spots):
            more = [ids | {a.player_id} for a in self.wire if a.player_id not in ids]
            if more:
                ids = max(more, key=val)
        worst = self.spare([a for a in roster if a.slot != "IR"], keep, ids)
        if worst and not protected(self.board, worst):
            ids = max([ids] + [ids - {worst.player_id} | {a.player_id} for a in self.wire if a.player_id not in ids],
                      key=val)
        return frozenset(ids), cuts, spots

    def worth(self, roster: list[Asset], keep: frozenset = frozenset()):
        """((week, ROS) on projection, (week, ROS) on form, cuts, open spots) of the roster as `fielded`."""
        ids, cuts, spots = self.fielded(roster, keep)
        return self.lineups.totals(ids), self.form_lineups.totals(ids), cuts, spots

    def base(self, team: int):
        if team not in self._base:
            self._base[team] = self.worth(self.teams[team])
        return self._base[team]


# ---------------- one trade ----------------

@dataclass
class Side:
    """What the trade does to one team."""
    team: int
    gives: list[Asset]
    gets: list[Asset]
    vor_out: float
    vor_in: float
    cuts: list[Asset]           # forced by the cap because of the trade
    cut_vor: float
    open_spots: int             # extra open spots (filled at replacement level in the gains)
    week_gain: float            # lineup FP, rest of this matchup
    ros_gain: float             # lineup FP, after it through the fantasy final
    form_gain: float            # both, with every player at his actual season average
    form_out: float = 0.0       # the packages' VOR on actual season form
    form_in: float = 0.0
    due: list[Asset] = field(default_factory=list)      # cuts the roster needs without the trade (healthy on IR)

    @property
    def net(self) -> float:
        """Neutral value gained, the forced cut included."""
        return self.vor_in - self.vor_out - self.cut_vor

    @property
    def gain(self) -> float:
        return self.week_gain + self.ros_gain


@dataclass
class Accept:
    """The offer as the other manager sees it."""
    gets: list[tuple[str, float]]       # (player, FP per game as he reads him), best first
    gives: list[tuple[str, float]]
    best_asked: bool            # we ask for his best player and give back nobody who looks better
    index: float
    label: str                  # "likely" | "possible" | "unlikely"


@dataclass
class TradeEval:
    me: Side
    them: Side
    fair: bool
    verdict: str
    accept: Accept

    @property
    def sure_gain(self) -> float:
        """The smaller of our gains on projection and on actual form: suggestions rank on it (picking the best of
        many trades on one measure picks its errors)."""
        return min(self.me.gain, self.me.form_gain)


def side(m: Market, team: int, gives: list[Asset], gets: list[Asset]) -> Side:
    gone = {a.player_id for a in gives}
    (w0, r0), (fw0, fr0), cuts0, spots0 = m.base(team)
    after = [a for a in m.teams[team] if a.player_id not in gone] + gets
    (w1, r1), (fw1, fr1), cuts1, spots1 = m.worth(after, frozenset(a.player_id for a in gets))
    already = {a.player_id for a in cuts0}
    cuts = [a for a in cuts1 if a.player_id not in already]
    return Side(team, gives, gets, sum(map(m.vor, gives)), sum(map(m.vor, gets)), cuts, sum(map(m.vor, cuts)),
                max(0, spots1 - spots0), w1 - w0, r1 - r0, fw1 + fr1 - fw0 - fr0,
                sum(m.vor(a, form=True) for a in gives), sum(m.vor(a, form=True) for a in gets), cuts0)


def allowed_gap(vor_in: float, vor_out: float) -> float:
    return max(FAIR_GAP_MIN, FAIR_GAP * max(vor_in, vor_out))


def fairness(me: Side, them: Side) -> tuple[bool, str]:
    """The hard rule: even on neutral value both ways, on the projection and on actual season form, and still so for
    each side after its forced cuts."""
    texts = []
    for v_in, v_out, lens in ((me.vor_in, me.vor_out, ""), (me.form_in, me.form_out, " on actual season form")):
        gap, ok = v_in - v_out, allowed_gap(v_in, v_out)
        nums = f"VOR {v_in:.0f} in vs {v_out:.0f} out{lens} ({gap:+.0f}, allowed +/-{ok:.0f})"
        if abs(gap) > ok:
            return False, f"REFUSE: lopsided {'against us' if gap < 0 else 'in our favour'}{lens}: {nums}"
        texts.append(nums)
    nums, ok = "; ".join(texts), allowed_gap(me.vor_in, me.vor_out)
    for s, who in ((me, "us"), (them, "them")):
        if s.net < -ok:
            return False, (f"REFUSE: even on the players exchanged, but the roster cut ({_names(s.cuts)}, VOR "
                           f"{s.cut_vor:.0f}) costs {who} too much: {nums}")
    return True, f"fair: {nums}"


def acceptance(m: Market, team: int, gives: list[Asset], gets: list[Asset]) -> Accept:
    """How the offer looks to `team`, which would give `gives` and get `gets`."""
    seen = lambda a: m.seen.get(a.player_id, 0.0)       # noqa: E731
    inn, out = (sorted(xs, key=seen, reverse=True) for xs in (gets, gives))
    k = min(len(inn), len(out))
    edge = sum(map(seen, inn[:k])) - sum(map(seen, out[:k])) + sum(map(m.over_wire, inn[k:])) \
        - sum(map(m.over_wire, out[k:]))
    best = max(m.teams[team], key=seen)
    asked = any(a.player_id == best.player_id for a in gives) and max(map(seen, gets), default=0.0) < seen(best)
    top = max(map(seen, gives + gets), default=0.0)
    index = (edge / top if top else 0.0) - (BEST_PENALTY if asked else 0.0)
    label = "unlikely" if index < ACCEPT_MIN else "likely" if index >= ACCEPT_LIKELY else "possible"
    return Accept([(a.name, seen(a)) for a in inn], [(a.name, seen(a)) for a in out], asked, index, label)


def evaluate(m: Market, me: int, them: int, give: list[int], get: list[int]) -> TradeEval:
    """We send `give` (player ids) to `them` for `get`."""
    mine, theirs = ({a.player_id for a in m.teams[t]} for t in (me, them))
    missing = [p for p in give if p not in mine] + [p for p in get if p not in theirs]
    if missing:
        raise LookupError(f"not on the rosters: {', '.join(str(p) for p in missing)}")
    out, inn = [m.asset(p) for p in give], [m.asset(p) for p in get]
    a, b = side(m, me, out, inn), side(m, them, inn, out)
    fair, verdict = fairness(a, b)
    return TradeEval(a, b, fair, verdict, acceptance(m, them, inn, out))


def completed(m: Market, names: dict[int, str], trade) -> dict | None:
    """Each side of a trade already made (agents/league_watcher.Trade; the rosters are the ones after it), as the watcher's
    flags read it: {team name: agents/trade_analyst.Side}. None when a traded player is on no roster anymore."""
    from agents.trade_analyst import Side as Seen
    ids = {n.strip(): t for t, n in names.items()}
    by_name = {a.name: a for r in m.teams.values() for a in r}
    if any(p not in by_name for _, _, p in trade.moves) or any(t.strip() not in ids for t in trade.teams):
        return None
    out = {}
    for t in trade.teams:
        roster = m.teams[ids[t.strip()]]
        got, sent = ([by_name[p] for p in ps] for ps in (trade.received(t), trade.sent.get(t, [])))
        came = frozenset(a.player_id for a in got)
        (w0, r0), *_ = m.worth([a for a in roster if a.player_id not in came] + [_reslot(a, "BE") for a in sent])
        (w1, r1), *_ = m.worth(roster, came)
        out[t] = Seen(t, [a.name for a in sent], [a.name for a in got], sum(map(m.vor, sent)), sum(map(m.vor, got)),
                      w1 + r1 - w0 - r0, w1 - w0)
    return out


# ---------------- suggestions ----------------

def suggestable(m: Market, a: Asset) -> bool:
    """Healthy, a real sample this season, and worth more than a throw-in: other players are left to a trade you name
    yourself."""
    if a.gp < MIN_GP or a.out or a.out_for_season or m.vor(a) < MIN_PIECE:
        return False
    o = next((o for d in m.board.days if (o := m.board.outlooks.get(d, {}).get(a.player_id)) and o.game), None)
    return o is None or o.p >= MIN_P


def even(m: Market, give: list[Asset], get: list[Asset]) -> bool:
    """The packages alone pass the fairness gap on both measures (cuts are checked in `fairness`)."""
    for form in (False, True):
        v_out, v_in = (sum(m.vor(a, form) for a in xs) for xs in (give, get))
        if abs(v_in - v_out) > allowed_gap(v_in, v_out):
            return False
    return True


def shapes(mine: list[Asset], theirs: list[Asset]):
    """1-for-1, 2-for-1 and 1-for-2."""
    for a in mine:
        for b in theirs:
            yield [a], [b]
    for pair in combinations(mine, 2):
        for b in theirs:
            yield list(pair), [b]
    for a in mine:
        for pair in combinations(theirs, 2):
            yield [a], list(pair)


def suggest(m: Market, me: int, limit: int = SUGGEST, per_team: int = PER_TEAM, min_gain: float = MIN_GAIN,
            rank=lambda e: e.sure_gain) -> list[TradeEval]:
    """Fair trades the other manager could take that help our lineup on projection AND actual form, best first.
    The cheap tests (value, what they see) run first; what is left gets the full lineup evaluation."""
    mine = [a for a in m.teams[me] if suggestable(m, a)]
    out: list[TradeEval] = []
    for team in (t for t in m.teams if t != me):
        found = []
        for give, get in shapes(mine, [a for a in m.teams[team] if suggestable(m, a)]):
            if not even(m, give, get) or acceptance(m, team, get, give).label == "unlikely":
                continue
            s = side(m, me, give, get)
            if min(s.gain, s.form_gain) < min_gain:
                continue
            ev = evaluate(m, me, team, [a.player_id for a in give], [a.player_id for a in get])
            if ev.fair and min(ev.them.gain, ev.them.form_gain) >= THEIR_MIN:
                found.append(ev)
        best: dict[frozenset, TradeEval] = {}
        for ev in sorted(found, key=rank, reverse=True):        # one deal per target: variants of an ask are noise
            best.setdefault(frozenset(a.player_id for a in ev.me.gets), ev)
        out += list(best.values())[:per_team]
    return sorted(out, key=rank, reverse=True)[:limit]


# ---------------- proposals ----------------

def closed(now: datetime, deadline: datetime | None) -> bool:
    return deadline is not None and now > deadline


def _names(xs: list[Asset]) -> str:
    return " + ".join(a.name for a in xs)


def lines(ev: TradeEval, them: str) -> list[str]:
    """The evaluation in words (both sides, cuts and open spots, what they see)."""
    m, t, c = ev.me, ev.them, ev.accept
    out = [ev.verdict,
           f"Our lineup: {m.week_gain:+.1f} FP this matchup, {m.ros_gain:+.0f} after it through the fantasy final "
           f"({m.form_gain:+.0f} in all on actual season form)",
           f"{them} lineup: {t.week_gain:+.1f} FP this matchup, {t.ros_gain:+.0f} after it "
           f"({t.form_gain:+.0f} in all on form)"]
    for s, who in ((m, "We"), (t, them)):
        if s.due:
            out.append(f"{who} must cut someone with or without this trade (a healthy player on IR needs a spot). Counted "
                       f"here as the player the lineup misses least: {_names(s.due)} without it"
                       + (f", {_names(s.cuts)} with it" if s.cuts else ""))
        elif s.cuts:
            out.append(f"{who} must cut {_names(s.cuts)} to stay within the roster (VOR {s.cut_vor:.0f})")
        if s.open_spots:
            out.append(f"{who} {'get' if who == 'We' else 'gets'} {s.open_spots} open roster spot(s), counted at the "
                       "best free agent's value")
    look = lambda xs: " + ".join(f"{n} {v:.1f}" for n, v in xs)        # noqa: E731
    out.append(f"What they see (FP/G from ESPN's average and name value): get {look(c.gets)}, give {look(c.gives)}; "
               f"index {c.index:+.2f}: {c.label}"
               + (". It asks for their best player" if c.best_asked else ""))
    return out


def proposal(ev: TradeEval, them: str, period: int, closes_at: datetime | None, deadline: datetime | None = None,
             checks: list[str] | None = None, terms: str = ""):
    """The trade as a Proposal (core/proposal.py contract). It closes with the decision window its numbers are for,
    or at the trade deadline if that comes first."""
    from core.proposal import Proposal
    m = ev.me
    ends = min((x for x in (closes_at, deadline) if x), default=None)
    return Proposal(
        kind="trade",
        move={"with": them, "give": [a.name for a in m.gives], "give_ids": [a.player_id for a in m.gives],
              "get": [a.name for a in m.gets], "get_ids": [a.player_id for a in m.gets], "period": period,
              "closes_at": ends.isoformat(timespec="minutes") if ends else None},
        title=f"TRADE with {them}: give {_names(m.gives)}, get {_names(m.gets)}",
        why=f"Our best lineup gains {m.gain:+.0f} FP through the fantasy final on projection and {m.form_gain:+.0f} on "
            f"actual season form. {ev.verdict[0].upper() + ev.verdict[1:]}.",
        week_fp=round(m.week_gain, 1), ros_fp=round(m.ros_gain),
        give_up=f"{_names(m.gives)} (VOR {m.vor_out:.0f} FP)"
                + (f"; we must also cut {_names(m.cuts)} (VOR {m.cut_vor:.0f})" if m.cuts and not m.due else
                   f"; the cut our IR already forces becomes {_names(m.cuts)} instead of {_names(m.due)}" if m.cuts else ""),
        closes_at=ends,
        how="Send the offer yourself in the ESPN app" + (f" before {ends:%a %b %d %H:%M}" if ends else "") + "."
            + (f" {terms}" if terms else ""),
        checks=lines(ev, them)[1:] + (checks or []))


# ---------------- the live plan ----------------

@dataclass
class TradePlan:
    """The engine's trade ideas for the decision window (read-only: proposals only)."""
    target_period: int
    day: str
    stats_through: str
    closes_at: datetime | None
    deadline: datetime | None
    me: int
    names: dict[int, str]                   # team id -> name, in memory only
    market: Market | None                   # None: the deadline has passed
    suggestions: list[TradeEval]
    unverified: list[str]
    news: dict[int, str]                    # latest headline per player
    terms: str
    notes: list[str] = field(default_factory=list)

    def find(self, name: str, team: int | None = None) -> tuple[int, Asset]:
        """(team id, player) by name on any roster (`team`: only there)."""
        want = name.casefold()
        for t, r in self.market.teams.items():
            if team in (None, t):
                for a in r:
                    if a.name.casefold() == want:
                        return t, a
        raise LookupError(f"{name} is on no roster" if team is None else f"{name} is not on that roster")

    def checks(self, ev: TradeEval) -> list[str]:
        out = [self._form_line(a, tag) for xs, tag in ((ev.me.gives, "Out"), (ev.me.gets, "In")) for a in xs]
        out += [f"[News] {a.name}: {self.news[a.player_id]}" for a in ev.me.gives + ev.me.gets if a.player_id in self.news]
        who = {a.name for a in ev.me.gives + ev.me.gets}
        unver = [n for n in self.unverified if n in who]
        return out + ([f"P(plays) from unverified tag priors: {', '.join(unver)}"] if unver else [])

    def _form_line(self, a: Asset, tag: str) -> str:
        """Actual form next to the projection and his floor: a trade must hold on form, not on projection alone."""
        m = self.market
        o = next((o for d in m.board.days if (o := m.board.outlooks[d].get(a.player_id)) and o.game), None)
        txt = f"[{tag}] {a.name}: " + (f"{a.fpg:.1f} FP/G season over {a.gp} games" if a.fpg is not None else
                                       "no games this season")
        if o and o.pred:
            txt += f"; projected {o.pred.fp:.1f} if he plays, P(plays) {o.p:.2f}"
            if o.floor is not None:
                txt += f", bad night (1 in 10) {o.floor:.0f}"
            if a.fpg and abs(o.pred.fp / a.fpg - 1) > 0.20:
                txt += f". Projection {o.pred.fp / a.fpg - 1:+.0%} vs his season: confirm the role with news"
        return txt + f". VOR {m.vor(a):.0f}, {m.games_left(a)} games left."

    def proposals(self) -> list:
        return [proposal(ev, self.names[ev.them.team], self.target_period, self.closes_at, self.deadline,
                         self.checks(ev), self.terms) for ev in self.suggestions]


def trade_terms(s) -> str:
    """The league's trade rules in words (core.league_settings.LeagueSettings, read from ESPN)."""
    if s.trades_immediate:
        out = "Trades process at once in this league (no review, no veto): check injury news right before sending."
    else:
        out = f"Trades have a {s.trade_review_hours}-hour review" \
            + (f" ({s.trade_veto_votes} veto votes block one)" if s.trade_veto_votes else "") + "."
    return out + (f" Trade deadline: {s.trade_deadline:%a %b %d %Y %H:%M}." if s.trade_deadline else "")


def plan_live(con, league, team, win, now: datetime, hist=None, model=None, table=None, pool_raw=None,
              suggestions: bool = True, headlines=None) -> TradePlan:
    """The market for `win.target_period` (core.timing.decision_window) from ESPN's live rosters and free agents and
    the store's history (and the news: `headlines`, see engine/moves.live_board), and our suggestions in it. Nothing is
    written to ESPN."""
    from core.league_settings import current
    from engine.backtest import SeasonAverage
    from engine.moves import live_board

    s = current()
    names = {t.team_id: t.team_name.strip() for t in league.teams}
    if closed(now, s.trade_deadline):
        return TradePlan(win.target_period, "", "", win.closes_at, s.trade_deadline, team.team_id, names, None, [], [],
                         {}, trade_terms(s), [f"The trade deadline ({s.trade_deadline:%b %d %Y %H:%M}) has passed."])
    rostered = [(p, t.team_id) for t in league.teams for p in t.roster]
    lb = live_board(con, league, [p for p, _ in rostered], win, hist=hist, model=model, table=table, pool_raw=pool_raw,
                    through_final=True, headlines=headlines, now=now)
    form = lb.refill(SeasonAverage())
    by_id = {a.player_id: a for a in lb.board.roster}
    teams: dict[int, list[Asset]] = {}
    for p, t in rostered:
        teams.setdefault(t, []).append(by_id[p.playerId])
    market = Market(lb.board, form, teams, lb.dates, seen_from_store(con, lb.hist, lb.season, lb.board.roster + lb.board.pool))
    plan = TradePlan(win.target_period, lb.day, lb.through, win.closes_at, s.trade_deadline, team.team_id, names, market,
                     suggest(market, team.team_id) if suggestions else [], lb.unverified, {}, trade_terms(s))
    who = {a.player_id for ev in plan.suggestions for a in ev.me.gives + ev.me.gets}
    plan.news = latest_news(con, who, now)
    return plan


def name_values(con, season: int) -> dict[int, float]:
    """ESPN's preseason projection (FP per game under the league's scoring) per player: his name value. It doesn't move
    during the season, so the latest recorded snapshot serves past dates too."""
    return {pid: v for pid, v in con.execute(
        "SELECT p.player_id, p.proj_fpg FROM player_status p JOIN snapshots s USING(snap_id) "
        "WHERE s.season = ? AND p.proj_fpg IS NOT NULL ORDER BY s.taken_at", (season,)) if v}


def seen_from_store(con, hist, season: int, assets: list[Asset]) -> dict[int, float]:
    """`seen_value` per player; a player ESPN projected nothing for goes by his season average."""
    name = name_values(con, season)
    return {a.player_id: seen_value(a.fpg, a.gp, name.get(a.player_id)) for a in assets}


def latest_news(con, player_ids: set[int], now: datetime, days: int = 7) -> dict[int, str]:
    """The newest stored headline per player over the last `days` days."""
    out: dict[int, str] = {}
    since = (now - timedelta(days=days)).isoformat(timespec="seconds")
    for pid in player_ids:
        r = con.execute("SELECT published, headline, source FROM news WHERE player_id = ? AND published >= ? AND dup_of "
                        "IS NULL ORDER BY published DESC LIMIT 1", (pid, since)).fetchone()
        if r:
            out[pid] = f"{r[0][:10]} {r[1]} ({r[2]})"
    return out
