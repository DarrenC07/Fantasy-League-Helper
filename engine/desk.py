"""One look at the league: what every engine decision starts from. Read-only toward ESPN.

`look()` works out the two windows (lineup and roster moves, core/timing.py), takes each one's rosters (engine/live.rosters),
fetches the injury inputs and fits the models once. The full run (engine/report.py) and the command-line tools (scripts/) both
start here and ask it for the lineup, the moves, the trades and the matchup projection, so they show the same numbers.
"""
from dataclasses import dataclass, field
from datetime import datetime

from core.league_settings import current
from core.timing import decision_window, roster_window
from engine import lineup, live, moves, official, trades
from engine.moves import LiveBoard


@dataclass
class Desk:
    con: object
    league: object
    now: datetime
    win: object                 # the lineup's window
    roster_win: object          # adds, drops, IR moves and trades
    tonight: object             # the league on the day of the lineup
    later: object               # ... and on the day of the roster moves
    me: object                  # our team in `later`
    opp: object                 # the opponent's, None if not known
    free: list                  # engine/moves.fetch_pool
    inj: live.Injuries
    models: dict                # history, warmed projection, absence table
    day: str                    # the lineup's date
    notes: list[str] = field(default_factory=list)

    def lineup(self):
        return lineup.plan_live(self.con, self.tonight, live.our_team(self.tonight, self.me), self.win, self.now,
                                news=self.inj.tonight(self.day), **self.models)

    def moves(self):
        return moves.plan_live(self.con, self.later, self.me, self.roster_win, self.now, **self._market())

    def trades(self, suggestions: bool = True):
        return trades.plan_live(self.con, self.later, self.me, self.roster_win, self.now, suggestions=suggestions,
                                **self._market())

    def race(self):
        from engine import week
        return week.project(self.con, self.league, self.later, self.me, self.win, self.now, self.inj, **self.models)

    def board(self) -> "LiveBoard":
        """Every rostered player and the free agents on the outlook of the roster moves."""
        everyone = [p for t in self.later.teams for p in t.roster]
        return moves.live_board(self.con, self.later, everyone, self.roster_win, now=self.now, **self._market())

    def _market(self) -> dict:
        return dict(pool_raw=self.free, headlines=self.inj.news, **self.models)


def look(con, league, me, now: datetime, opp=None, get=None) -> Desk:
    """`get`: how the official report is downloaded (official.fetch unless given)."""
    win = decision_window(league, now)
    tonight, later, stale = live.rosters(league, win)
    mine = live.our_team(later, me)
    opp = live.our_team(later, opp) if opp is not None else None
    free = moves.fetch_pool(league)
    ours = [p.playerId for t in (mine, opp) if t is not None for p in t.roster]
    inj = live.gather(con, league, now, win.target_slate.first_tip, ours, report=current().official_report, get=get,
                      pause=official.PAUSE_S)
    models, day = live.models(con, win)
    return Desk(con, league, now, win, roster_window(league, win), tonight, later, mine, opp, free, inj, models, day,
                [stale] if stale else [])
