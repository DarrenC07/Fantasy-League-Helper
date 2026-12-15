"""Game-night timing: when stats are final and when the next decision window closes.

How the league works in time:
- NBA games are played in the evening (local, ET here). A day's box scores are NOT final until
  the last game of the night ends, usually around midnight to 1 AM ET for West Coast tips.
- Lineups lock per player at that player's scheduled tip-off (daily lock, lock individually).
- So the DECISION WINDOW for day D+1 opens when day D's stats are final and closes at day D+1's
  first tip-off. That deadline matters for whole-lineup work and for adds, because a player added
  after his game starts cannot score that day. Each player can still move until his own tip.

Every agent should call decision_window() first and:
- judge players on stats only from days whose slate is final (never on a half-finished night),
- aim proposals at window.target_period and say when the window closes (window.closes_at).
"""
from dataclasses import dataclass
from datetime import datetime, timedelta

# Tip to final buzzer is about 2h15m. Add a cushion for OT and ESPN stat corrections.
GAME_LENGTH = timedelta(hours=2, minutes=45)
LOOKAHEAD_DAYS = 10


@dataclass
class Slate:
    period: int
    tips: list[datetime]
    all_official: bool

    @property
    def first_tip(self) -> datetime | None:
        return self.tips[0] if self.tips else None

    @property
    def last_tip(self) -> datetime | None:
        return self.tips[-1] if self.tips else None

    @property
    def est_final(self) -> datetime | None:
        return self.last_tip + GAME_LENGTH if self.tips else None


def slate(league, period: int) -> Slate:
    """All NBA tip-offs for one scoring period, from the league's pro schedule."""
    games = {}
    for team_sched in league.pro_schedule.values():
        for g in team_sched.get(str(period), []):
            games[g["id"]] = g
    tips = sorted(datetime.fromtimestamp(g["date"] / 1000) for g in games.values())
    official = bool(games) and all(g.get("statsOfficial") for g in games.values())
    return Slate(period, tips, official)


@dataclass
class Window:
    phase: str               # "before_lock" | "games_live" | "all_tipped" | "stats_final"
    stats_final_through: int  # last scoring period whose stats can be trusted as complete
    target_period: int        # day the next lineup/roster decisions are for
    target_slate: Slate
    closes_at: datetime | None  # first tip of the target day = deadline for full-lineup changes

    def describe(self, now: datetime) -> str:
        if self.closes_at is None:
            return f"No NBA games scheduled in the next {LOOKAHEAD_DAYS} days."
        left = self.closes_at - now
        h, m = divmod(int(left.total_seconds()) // 60, 60)
        day = self.closes_at.strftime("%a %b %d")
        if self.phase == "games_live":
            return (f"Games are LIVE today (period {self.target_period}). Today's stats are partial. "
                    f"Only players with later tips can still move; next tip {self.closes_at:%H:%M}.")
        if self.phase == "all_tipped":
            return (f"Tonight's games have all tipped (period {self.stats_final_through + 1}); stats are partial until "
                    f"the last one ends. Next decisions: {day} (period {self.target_period}), first tip "
                    f"{self.closes_at:%H:%M} ({h}h{m:02d}m left).")
        return (f"Decision window OPEN for {day} (period {self.target_period}): "
                f"closes at first tip {self.closes_at:%H:%M} ({h}h{m:02d}m left).")


def decision_window(league, now: datetime | None = None) -> Window:
    now = now or datetime.now()
    today = league.scoringPeriodId
    s = slate(league, today)

    if s.tips and now < s.first_tip:
        return Window("before_lock", today - 1, today, s, s.first_tip)

    live = bool(s.tips) and not s.all_official and now < s.est_final
    if live:
        # Mid-slate: later-tipping players can still be changed until their own tip (the next one closes first).
        unlocked = [t for t in s.tips if t > now]
        if unlocked:
            return Window("games_live", today - 1, today, s, unlocked[0])
        # Every game has tipped: nothing about today can change any more, but its stats are still partial.
        # Decisions now aim at the next game day (deadline = its first tip), judged on stats through yesterday.

    # Tonight is done (or no games today, or all tipped): target the next game day.
    phase, final = ("all_tipped", today - 1) if live else ("stats_final", today)
    for p in range(today + 1, today + 1 + LOOKAHEAD_DAYS):
        nxt = slate(league, p)
        if nxt.tips:
            return Window(phase, final, p, nxt, nxt.first_tip)
    return Window(phase, final, today + 1, Slate(today + 1, [], False), None)
