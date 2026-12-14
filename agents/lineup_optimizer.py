"""Lineup optimizer: picks each day's starters to maximize projected FP. Read-only: proposes, never sets.

Slots come from the league settings (e.g. PG, SG, SF, PF, C, G, F, UT x3). Eligibility comes from ESPN's eligibleSlots.
Daily lock: once a player's game has started, his slot for that day is fixed.
"""
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
from scipy.optimize import linear_sum_assignment

from core.league_settings import current
from core.models import PlayerView
from core.projection import UNAVAILABLE, expected_fp
from core.schedule import game_start



def starter_slots() -> list[str]:
    """The league's starting slots, one entry per slot (league settings)."""
    return list(current().starter_slots)


KEEP_BONUS = 1e-3  # tie-break: prefer the current slot so we never propose pointless shuffles


@dataclass
class Candidate:
    name: str
    eligible: set[str]
    value: float           # expected FP today (0 if no game / unavailable)
    current_slot: str      # ESPN slot right now ("BE", "UT", "PG", ...)
    locked: bool = False   # game already started today


@dataclass
class DayLineup:
    period: int
    starters: dict[str, str] = field(default_factory=dict)   # player -> slot
    bench_with_games: list[str] = field(default_factory=list)
    projected: float = 0.0


def optimize(cands: list[Candidate], slots: list[str] | None = None) -> DayLineup:
    """Max-weight assignment of players to starter slots. Locked starters stay put."""
    slots = starter_slots() if slots is None else list(slots)
    starting = set(slots)
    fixed: dict[str, str] = {}
    for c in cands:
        if c.locked and c.current_slot in slots:
            fixed[c.name] = c.current_slot
            slots.remove(c.current_slot)
    # Idle current starters stay in (via KEEP_BONUS) unless someone with a game needs the slot.
    free = [c for c in cands if not c.locked and (c.value > 0 or c.current_slot in starting)]

    result = DayLineup(period=-1, starters=dict(fixed))
    if free and slots:
        # Rows = players, cols = slots; maximize value -> minimize negative.
        cost = np.zeros((len(free), len(slots)))
        for i, c in enumerate(free):
            for j, s in enumerate(slots):
                if s in c.eligible:
                    cost[i, j] = -(c.value + (KEEP_BONUS if s == c.current_slot else 0))
        rows, cols = linear_sum_assignment(cost)
        for i, j in zip(rows, cols):
            if cost[i, j] < 0:  # eligible and worth something
                result.starters[free[i].name] = slots[j]
    by_name = {c.name: c for c in cands}
    result.projected = sum(by_name[n].value for n in result.starters if not by_name[n].locked)
    result.bench_with_games = sorted(
        (c.name for c in cands if c.value > 0 and c.name not in result.starters and not c.locked),
        key=lambda n: -by_name[n].value)
    return result


def team_candidates(team, year: int, period: int, now: datetime) -> list[Candidate]:
    """Active-roster candidates for one day. IR players are never candidates."""
    from agents.adjustments import period_weight
    out = []
    for p in team.roster:
        if p.lineupSlot == "IR":
            continue
        v = PlayerView.from_espn(p, year)
        start = game_start(p, period)
        out.append(Candidate(
            name=p.name,
            eligible=set(p.eligibleSlots),
            value=expected_fp(v) * period_weight(p.name, period) if start else 0.0,
            current_slot=p.lineupSlot,
            locked=bool(start and start <= now),
        ))
    return out


@dataclass
class SlotChange:
    player: str
    from_slot: str
    to_slot: str
    value: float


def changes_vs_current(cands: list[Candidate], best: DayLineup) -> list[SlotChange]:
    """Moves needed to go from ESPN's current lineup to the optimal one (today only)."""
    starting = set(starter_slots())
    out = []
    for c in cands:
        if c.locked:
            continue
        target = best.starters.get(c.name, "BE")
        now_slot = c.current_slot if c.current_slot in starting else "BE"
        # Moving between two flexible slots of the same kind is not a real change.
        if target != now_slot:
            out.append(SlotChange(c.name, c.current_slot, target, c.value))
    return sorted(out, key=lambda m: (m.to_slot == "BE", -m.value))


def current_projection(cands: list[Candidate]) -> float:
    """FP the CURRENT lineup would score today (unlocked starters with games)."""
    return sum(c.value for c in cands
               if not c.locked and c.current_slot in set(starter_slots()))


def healthy_on_ir(team, year: int) -> list[PlayerView]:
    """IR players no longer OUT. Auto-reactivate is OFF and IR lock is ON, so these block transactions."""
    return [v for p in team.roster if p.lineupSlot == "IR"
            for v in [PlayerView.from_espn(p, year)] if v.injury not in UNAVAILABLE]


# ---------------- Agent entry points (used by scripts/lineup.py and the orchestrator) ----------------

NEVER_LOCKED = datetime.min  # for future days nothing has tipped yet


@dataclass
class LineupPlan:
    target_period: int
    switched_from: int | None          # league window day we skipped because none of ours play
    our_tips: list[datetime]
    cands: list[Candidate]
    best: DayLineup
    current: float
    moves: list[SlotChange]
    tips_by_player: dict[str, datetime | None]
    dtd: list[str]
    healthy_ir: list[PlayerView]

    def adjust_checks(self) -> list[str]:
        """Role / rest multipliers that changed a value on the target day (projection adjustments)."""
        from agents.adjustments import get
        out = []
        for c in self.cands:
            r = get(c.name)
            w = r.pw.get(self.target_period, 1.0) if r else 1.0
            if c.value > 0 and w != 1.0:
                out.append(f"{c.name} counted at x{w:.2f} today ({r.why})")
        return out

    def proposal(self, closes_fallback: datetime | None = None):
        """One `lineup` proposal for the target day, or None if the lineup is already optimal."""
        from core.proposal import Proposal
        if not self.moves:
            return None
        changes = sorted([m.player, m.from_slot, m.to_slot] for m in self.moves)
        tips = [self.tips_by_player[m.player] for m in self.moves if self.tips_by_player.get(m.player)]
        closes = min(tips) if tips else closes_fallback
        gain = self.best.projected - self.current
        starts = [m.player for m in self.moves if m.to_slot != "BE" and m.from_slot in ("BE", "")]
        sits = [m.player for m in self.moves if m.to_slot == "BE"]
        shifts = [f"{m.player} {m.from_slot}->{m.to_slot}" for m in self.moves
                  if m.to_slot != "BE" and m.from_slot not in ("BE", "")]
        day = f" ({self.our_tips[0]:%a %b %d})" if self.our_tips else ""
        parts = ([f"start {', '.join(starts)}"] if starts else []) +                 ([f"bench {', '.join(sits)}"] if sits else []) + ([f"move {', '.join(shifts)}"] if shifts else [])
        return Proposal(
            kind="lineup",
            move={"period": self.target_period, "changes": changes},
            title=f"Lineup for period {self.target_period}{day}: " + "; ".join(parts),
            why=f"Best projected lineup for that day: {self.current:.1f} -> {self.best.projected:.1f} FP.",
            week_fp=round(gain, 1), ros_fp=None,
            give_up=(f"Benches {', '.join(sits)}." if sits else "Nothing."),
            closes_at=closes,
            how="Lineup change on ESPN. Each player can move until his own tip; do all of them before "
                "the earliest tip listed.",
            checks=([f"Day-to-day (discounted 25%): {', '.join(self.dtd)}"] if self.dtd else [])
                   + self.adjust_checks(),
        )


def plan_lineup(league, team, year: int, win, now: datetime) -> LineupPlan:
    """Optimal lineup for the decision window's day, or our next game day if none of ours play."""
    today = league.scoringPeriodId
    active = [p for p in team.roster if p.lineupSlot != "IR"]
    t = win.target_period
    lock_now = now if t == today else NEVER_LOCKED
    cands = team_candidates(team, year, t, lock_now)
    switched = None
    if not any(c.value > 0 and not c.locked for c in cands):
        nxt = next((p for p in range(t + 1, t + 11) if any(game_start(pl, p) for pl in active)), None)
        if nxt:
            switched, t, lock_now = t, nxt, NEVER_LOCKED
            cands = team_candidates(team, year, t, lock_now)
    best = optimize(cands)
    players = {p.name: p for p in team.roster}
    return LineupPlan(
        target_period=t,
        switched_from=switched,
        our_tips=sorted(game_start(pl, t) for pl in active if game_start(pl, t)),
        cands=cands,
        best=best,
        current=current_projection(cands),
        moves=changes_vs_current(cands, best),
        tips_by_player={p.name: game_start(p, t) for p in active},
        dtd=[c.name for c in cands
             if c.value > 0 and players[c.name].injuryStatus in ("DAY_TO_DAY", "QUESTIONABLE")],
        healthy_ir=healthy_on_ir(team, year),
    )


# WeekProjection / week_projection live in agents/league_watcher.py.
