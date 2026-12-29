"""Game-night run schedule: when the post-final run and the pre-lock re-checks happen. Pure, read-only.

Two run types on top of the morning report (each one tracks first, writes the report, notifies Discord):
- post_final: once a slate's stats are final (`core.timing.Slate.est_final`), and not before POST_FINAL_AT
  (01:30 in the league's time zone, league.toml) on the morning after the slate. Its decision window is the
  next game day's (`decision_window` is "stats_final" by then). On the last night of a matchup it waits for
  ESPN's overnight rollover to the next matchup (`waits_for_rollover`).
- pre_lock: RECHECK_BEFORE (45 min) before the first tip of each tip-time cluster of the day, so a late
  scratch or a half-made lineup is caught before those players lock (daily lock, per player at his tip).
  A cluster is the tips within CLUSTER_SPAN of the cluster's first tip (7:00 + 7:30 = one cluster, 8:00 the next).

Times are machine-local naive datetimes, like core.timing. Only POST_FINAL_AT is a wall-clock time, read in
the league's time zone (`core.league_settings.current().tz`) and converted.

`select_run()` picks the one run that is due now: the latest one whose time has come and whose usefulness
hasn't run out (`until`: the cluster's first tip for a re-check, POST_FINAL_GRACE after a post-final run),
not already done, and not covered by another full run (the morning report, a recompute) in the last MIN_GAP.
Older due runs are passed over: one run with fresh data replaces them.

State (cache/game_nights.json, gitignored): the keys of runs done or passed over, the last full run's time
(written by every full run: morning report, game-night runs, the alert poll's recompute), the cached plan, and
`recompute_pending` when the alert poll had no time left for its re-run after a match (the due check does it).
"""
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path

from core.config import ROOT
from core.league_settings import current, tz_label
from core.timing import Slate

CLUSTER_SPAN = timedelta(minutes=30)       # tips this close to a cluster's first tip share one re-check
RECHECK_BEFORE = timedelta(minutes=45)     # pre-lock re-check this long before a cluster's first tip
POST_FINAL_AT = time(1, 30)                # earliest post-final run, league time zone
POST_FINAL_GRACE = timedelta(hours=6)      # a post-final run later than this is left to the morning report
MIN_GAP = timedelta(minutes=15)            # a full run this recently covers a due run
PRE_LOCK, POST_FINAL = "pre_lock", "post_final"
RECOMPUTE = "recompute"                    # not planned: the alert poll's deferred re-run after a match


@dataclass(frozen=True)
class PlannedRun:
    kind: str                       # PRE_LOCK | POST_FINAL
    at: datetime                    # when it should run (machine-local)
    until: datetime                 # no point running it after this
    period: int                     # the slate it belongs to
    tips: tuple[datetime, ...]      # the cluster (pre_lock) or the whole slate (post_final)
    note: str = ""                  # RECOMPUTE: why the re-run was asked for (not part of the key)

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.period}:{self.at:%Y%m%dT%H%M}"

    @property
    def label(self) -> str:
        if self.kind == PRE_LOCK:
            span = f"{self.tips[0]:%H:%M}" + (f"-{self.tips[-1]:%H:%M}" if self.tips[-1] != self.tips[0] else "")
            return f"Pre-lock re-check (tips {span} {tz_label()}, {len(self.tips)} game(s))"
        if self.kind == RECOMPUTE:
            return f"Re-run: {self.note}" if self.note else "Re-run after your move (deferred by the alert poll)"
        return f"Post-final run (period {self.period} stats final)"

    def to_dict(self) -> dict:
        return {"kind": self.kind, "at": self.at.isoformat(), "until": self.until.isoformat(),
                "period": self.period, "tips": [t.isoformat() for t in self.tips]}

    @classmethod
    def from_dict(cls, d: dict) -> "PlannedRun":
        return cls(d["kind"], datetime.fromisoformat(d["at"]), datetime.fromisoformat(d["until"]), int(d["period"]),
                   tuple(datetime.fromisoformat(t) for t in d["tips"]))


def tip_clusters(tips: list[datetime], span: timedelta = CLUSTER_SPAN) -> list[list[datetime]]:
    """Group tip times: a tip joins the current cluster while within `span` of that cluster's FIRST tip
    (anchored, so a run of half-hourly tips can't chain into one all-night cluster). Duplicates collapse."""
    out: list[list[datetime]] = []
    for t in sorted(set(tips)):
        if out and t - out[-1][0] <= span:
            out[-1].append(t)
        else:
            out.append([t])
    return out


def league_day(when: datetime) -> date:
    """The calendar date of a machine-local time in the league's time zone."""
    return when.astimezone(current().tz).date()


def league_time(day: date, t: time) -> datetime:
    """A wall-clock time in the league's time zone, as a machine-local naive datetime."""
    return datetime.combine(day, t, tzinfo=current().tz).astimezone().replace(tzinfo=None)


def recheck_runs(s: Slate) -> list[PlannedRun]:
    return [PlannedRun(PRE_LOCK, c[0] - RECHECK_BEFORE, c[0], s.period, tuple(c)) for c in tip_clusters(s.tips)]


def post_final_run(s: Slate) -> PlannedRun | None:
    """After the slate's estimated final buzzer, not before POST_FINAL_AT the next league day."""
    if not s.tips:
        return None
    at = max(s.est_final, league_time(league_day(s.first_tip) + timedelta(days=1), POST_FINAL_AT))
    return PlannedRun(POST_FINAL, at, at + POST_FINAL_GRACE, s.period, tuple(sorted(set(s.tips))))


def plan_runs(slates: list[Slate]) -> list[PlannedRun]:
    """Every run for these slates (re-checks + post-final), in time order."""
    runs = []
    for s in slates:
        runs += recheck_runs(s)
        pf = post_final_run(s)
        if pf:
            runs.append(pf)
    return sorted(runs, key=lambda r: (r.at, r.kind))


def plan_for(league, periods: range | None = None) -> list[PlannedRun]:
    """Runs for yesterday's, today's and the next two slates (ESPN rolls the scoring period overnight, so
    yesterday's post-final run and today's re-checks are both in here at any hour)."""
    from core.timing import slate
    sp = league.scoringPeriodId
    return plan_runs([slate(league, p) for p in (periods or range(max(1, sp - 1), sp + 3))])


def runs_on(plan: list[PlannedRun], day: date) -> list[PlannedRun]:
    """The runs that happen on one league day (for printing today's plan)."""
    return [r for r in plan if league_day(r.at) == day]


def select_run(plan: list[PlannedRun], now: datetime, done: set[str],
               last_full: datetime | None = None) -> tuple[PlannedRun | None, list[PlannedRun]]:
    """(the run to do now or None, the due runs passed over). Passed-over and covered runs should be marked
    done by the caller so they never fire later."""
    due = sorted((r for r in plan if r.key not in done and r.at <= now < r.until), key=lambda r: r.at)
    if not due:
        return None, []
    pick, older = due[-1], due[:-1]
    if last_full is not None and pick.at - MIN_GAP <= last_full <= now:
        return None, due            # a full run just happened: it covers these
    return pick, older


def waits_for_rollover(target_period: int, matchup_left: list[int]) -> bool:
    """At a matchup boundary the slate goes final before ESPN rolls to the next matchup (overnight): the window
    already targets the new matchup's first day while ESPN's current matchup has nothing left. Every agent works
    on the current matchup (acquisitions used, opponent, days left), so the post-final run waits for the rollover
    (the due check retries every few minutes until the run's `until`; after that the morning report covers it)."""
    return target_period not in matchup_left


def next_run(plan: list[PlannedRun], now: datetime, done: set[str]) -> PlannedRun | None:
    return next((r for r in sorted(plan, key=lambda r: r.at) if r.at > now and r.key not in done), None)


# ---------------- state (cache/game_nights.json) ----------------

CACHE = ROOT / "cache"
STATE_FILE = "game_nights.json"
PLAN_TTL = timedelta(hours=3)        # rebuild the plan from ESPN at least this often (postponements, new days)
KEEP_DONE = timedelta(days=4)


@dataclass
class RunState:
    done: dict[str, str] = field(default_factory=dict)      # run key -> what happened ("ran 01:31", "covered")
    last_full: str | None = None                            # iso time of the last full run (any kind)
    plan_built: str | None = None
    plan: list[dict] = field(default_factory=list)
    recompute_pending: bool = False                         # the alert poll deferred a re-run after a match
    recompute_reason: str | None = None                     # ...or asked for one (a status change of ours)
    last_posted: list[str] = field(default_factory=list)    # signature of the last run posted to Discord
    lineup_until: str | None = None                         # ...and when the lineup it proposed closes (iso)
    last_call: int = 0                                      # the period whose last call for roster moves is out
    lineup_moves: list = field(default_factory=list)        # [player, starts?] of the lineup last posted, by a run or an alert

    @classmethod
    def load(cls, cache_dir: Path = CACHE) -> "RunState":
        f = cache_dir / STATE_FILE
        return cls(**json.loads(f.read_text(encoding="utf-8"))) if f.exists() else cls()

    def save(self, now: datetime, cache_dir: Path = CACHE) -> None:
        old = (now - KEEP_DONE).strftime("%Y%m%dT%H%M")
        self.done = {k: v for k, v in self.done.items() if k.rsplit(":", 1)[-1] >= old}
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / STATE_FILE).write_text(json.dumps(self.__dict__, indent=1), encoding="utf-8")

    def runs(self) -> list[PlannedRun]:
        return [PlannedRun.from_dict(d) for d in self.plan]

    def plan_fresh(self, now: datetime) -> bool:
        return bool(self.plan_built) and now - datetime.fromisoformat(self.plan_built) < PLAN_TTL

    def set_plan(self, plan: list[PlannedRun], now: datetime) -> None:
        self.plan, self.plan_built = [r.to_dict() for r in plan], now.isoformat(timespec="seconds")

    def last_full_at(self) -> datetime | None:
        return datetime.fromisoformat(self.last_full) if self.last_full else None


def record_full_run(now: datetime, cache_dir: Path = CACHE) -> None:
    """Every full run (tracking + all agents) calls this, so a game-night run due minutes later is skipped."""
    st = RunState.load(cache_dir)
    st.last_full = now.isoformat(timespec="seconds")
    st.recompute_pending = False
    st.recompute_reason = None
    st.save(now, cache_dir)


def set_recompute_pending(now: datetime, cache_dir: Path = CACHE, reason: str | None = None) -> None:
    """The alert poll had no time left for its re-run, or saw something that changes the proposals (one of our
    players' status): the game-night due check does the re-run next (own time limit). Reasons accumulate."""
    st = RunState.load(cache_dir)
    st.recompute_pending = True
    if reason:
        st.recompute_reason = f"{st.recompute_reason}; {reason}" if st.recompute_reason else reason
    st.save(now, cache_dir)


__all__ = ["RunState", "record_full_run", "set_recompute_pending", "PlannedRun", "tip_clusters", "recheck_runs", "post_final_run", "plan_runs", "plan_for", "runs_on",
           "select_run", "next_run", "waits_for_rollover", "league_time", "league_day", "PRE_LOCK", "POST_FINAL", "RECOMPUTE"]
