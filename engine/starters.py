"""A starter of ours is ruled out or downgraded before his tip: say who to start instead. Read-only toward ESPN.

`check()` runs in every alert poll (agents/live_alerts.poll) while a player of ours has a tip ahead today. It reads ESPN's
news on our players and, with the switch on, the newest official injury report: at most one download per 15 minutes, never
an older one. A starter whose status got worse, to QUESTIONABLE or below, since we last said something about him sets it
off: one message with the lineup the next re-check would propose (same tags, same id).

What was said is kept in cache/starter_alerts.json for the day: by each alert, and by each full run once it is posted
(`remember`), ESPN's own tag included.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from core.league_settings import current
from core.proposal import Proposal
from core.schedule import game_start
from core.timing import decision_window
from engine import lineup as lineups
from engine import live, official, store
from engine.posts import tidy

STATE_FILE = "starter_alerts.json"
SEVERITY = {"PROBABLE": 1, "QUESTIONABLE": 2, "DOUBTFUL": 3, "OUT": 4, "SUSPENSION": 4, "INJURY_RESERVE": 4}
ALERT_FROM = SEVERITY["QUESTIONABLE"]
BETWEEN = official.EVERY - timedelta(seconds=30)        # between two downloads (polls don't start on the second)


@dataclass
class StarterAlert:
    text: str
    proposals: list[Proposal] = field(default_factory=list)


@dataclass
class State:
    day: str = ""
    known: dict[str, str] = field(default_factory=dict)     # player id -> the status last said (or seen, when harmless)
    asked: str | None = None                                # when a report was last downloaded

    @classmethod
    def load(cls, day: str, cache_dir: Path) -> "State":
        f = cache_dir / STATE_FILE
        st = cls(**json.loads(f.read_text(encoding="utf-8"))) if f.exists() else cls(day)
        return st if st.day == day else cls(day, asked=st.asked)

    def save(self, cache_dir: Path) -> None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / STATE_FILE).write_text(json.dumps(self.__dict__, indent=1), encoding="utf-8")


def severity(tag: str | None) -> int:
    return SEVERITY.get(tag or "", 0)


def ahead(league, me, win, now: datetime) -> list:
    """Our players with a tip still ahead today."""
    if win.target_period != league.scoringPeriodId:
        return []
    return [p for p in me.roster if p.lineupSlot != "IR" and (t := game_start(p, win.target_period)) and t > now]


def check(league, me, now: datetime, cache_dir: Path, refresh=None) -> StarterAlert | None:
    """One look. `refresh()` returns a fresh (league, me): called only when there is something to say."""
    win = decision_window(league, now)
    ours = ahead(league, me, win, now)
    if not ours:
        return None
    s = current()
    with store.opened() as con:
        day = con.execute("SELECT date FROM periods WHERE season = ? AND period = ?", (league.year, win.target_period)).fetchone()[0]
        st = State.load(day, cache_dir)
        problems = [live.sync_news(con, league, now, [p.playerId for p in ours], only_ours=True)]
        if s.official_report and download_due(con, st, now):
            st.asked = now.isoformat(timespec="seconds")
            st.save(cache_dir)                          # before the download: a crash must not repeat it
            problems.append(live.sync_report(con, now, pause=0.0, steps=0))
        for p in filter(None, problems):
            print(f"{now:%H:%M} starters: {p}")
        inj = live.stored(con, now, win.target_slate.first_tip, s.official_report)
        said = {p.playerId: inj.status(p.playerId, day) for p in ours}

        def worse(team) -> list:
            starting = set(s.starter_slots)
            return [p for p in team.roster if p.lineupSlot in starting and (hit := said.get(p.playerId))
                    and severity(hit[0]) >= max(ALERT_FROM, 1 + severity(st.known.get(str(p.playerId))))]
        hurt = worse(me)
        if hurt and refresh is not None:
            league, me = refresh()
            hurt = worse(me)
        out = None
        if hurt:
            try:
                plan, failed = lineups.plan_live(con, league, me, win, now, news=inj.tonight(day), **live.models(con, win)[0]), None
            except Exception as e:  # noqa: BLE001 - that he is out matters most
                plan, failed = None, type(e).__name__
            out = message(hurt, said, st, plan, failed, inj.early, win)
    st.known |= {str(pid): hit[0] for pid, hit in said.items() if hit}
    st.save(cache_dir)
    return out


def download_due(con, st: State, now: datetime) -> bool:
    slot = official.latest_slot(now)
    if con.execute("SELECT 1 FROM official_reports WHERE report_at = ?", (store.iso(slot),)).fetchone():
        return False                                    # the recorder or a full run has it
    return st.asked is None or now - datetime.fromisoformat(st.asked) >= BETWEEN


def message(hurt: list, said: dict, st: State, plan, failed: str | None, early: bool, win) -> StarterAlert:
    lines = []
    for p in hurt:
        tag, source = said[p.playerId]
        was = st.known.get(str(p.playerId))
        lines.append(f"!! **Starter alert**: {p.name} is {tag} ({source}{f'; was {was}' if was else ''}). "
                     f"His game tips {game_start(p, win.target_period):%a %H:%M}." + (" Early: this can still change." if early else ""))
    if plan is None:
        return StarterAlert(tidy("\n".join(lines + [f"The lineup couldn't be worked out ({failed}): pick a replacement yourself."])))
    tips = {c.name: plan.tips.get(c.player_id) for c in plan.cands}
    starts = [f"{n} at {to}, {ev:.1f} expected, locks {tips[n]:%a %H:%M}" for n, frm, to, ev in plan.moves
              if to != "BE" and frm in ("BE", "") and tips.get(n)]
    kept = [p for p in hurt if p.playerId in plan.best.starters]
    p = plan.proposal()
    if starts:
        lines.append(f"Start instead: {'; '.join(starts)}.")
    for x in kept:
        ev = plan.outlooks[x.playerId].ev
        lines.append(f"Keep him in: {x.name} is still worth {ev:.1f} expected, more than anyone on the bench." if ev > 0 else
                     f"Nobody{' else' if starts else ''} on the bench has a game left to replace {x.name}.")
    if p is not None:
        what = p.title.split(": ", 1)[-1]
        lines.append(f"Lineup `{p.id}`: {what}. {p.week_fp:+.1f} expected."
                     + (f" By {p.closes_at:%a %H:%M}." if p.closes_at else ""))
    return StarterAlert(tidy("\n".join(lines)), [p] if p is not None else [])


def remember(r, cache_dir: Path) -> None:
    """The statuses a posted full run (engine/report.EngineReport) was built on: the alerts don't repeat them."""
    st = State.load(r.lineup.day, cache_dir)
    tags = {a.player_id: a.tag for a in r.moves.board.roster}
    for c in r.lineup.cands:
        hit = r.injuries.status(c.player_id, r.lineup.day)
        worst = max((hit[0] if hit else None, tags.get(c.player_id)), key=severity)
        if worst:
            st.known[str(c.player_id)] = worst
    st.save(cache_dir)
