"""Game-night runs: the post-final run (~01:30 league time) and pre-lock re-checks 45 min before each tip cluster.

  python scripts/game_night.py                 # due check (the scheduled task, every 5 min): runs the one due run, if any
  python scripts/game_night.py --plan          # today's planned runs against the live slate (and the next one)
  python scripts/game_night.py --run pre_lock --dry-run     # one run of that type now: no Discord, no decisions,
  python scripts/game_night.py --run post_final --dry-run   #   report written to a temp folder, state untouched

Every due check also ticks the engine's recorder (engine/recorder.py): once per game day a pre-lock snapshot
(75 min before the first tip) and a post-final snapshot (once the slate's stats are final) go to cache/engine.db.

Each run is the daily flow (`orchestrator.run_tracked`): action tracking first, then every agent, then the report
(reports/YYYY-MM-DD.md + .proposals.json) and a Discord post. When the alert poll matched a move but had no
time left to re-run the agents (cache/game_nights.json `recompute_pending`), the next due check does that re-run. It proposes only: nothing executes unattended and
nothing is written to ESPN. Run times come from core/run_schedule.py (slates from core.timing, league time zone
from league.toml); the due check reuses a cached plan (cache/game_nights.json) and only loads the league to
rebuild it every few hours or to run.
"""
import argparse
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.orchestrator import Recheck, is_engine, mark_posted, post_text, recheck, run_tracked, write_report  # noqa: E402
from core.config import ConfigError, load_config  # noqa: E402
from core.espn_client import NETWORK_ERRORS, ESPNAuthError, get_league_retry, get_my_team  # noqa: E402
from core.league_settings import tz_label  # noqa: E402
from core.notify import send  # noqa: E402
from core.run_schedule import (POST_FINAL, PRE_LOCK, RECOMPUTE, PlannedRun, RunState, league_day, next_run,  # noqa: E402
                               plan_for, record_full_run, runs_on, select_run,
                               waits_for_rollover)
from core.timing import decision_window  # noqa: E402


def load(cfg, session: dict):
    if "league" not in session:
        session["league"] = get_league_retry(cfg, attempts=3, wait_s=20)
        session["me"] = get_my_team(session["league"], cfg)
    return session["league"], session["me"]


def execute(cfg, run: PlannedRun, now: datetime, session: dict, notify: bool, dry: bool) -> None:
    """One full run (tracking first) -> report -> Discord. Dry run: report to a temp folder, nothing else."""
    t0 = time.monotonic()
    league, me = load(cfg, session)
    if dry:
        with tempfile.TemporaryDirectory() as tmp:
            report = run_tracked(league, me, cfg.year, now, Path(tmp), Path(tmp), write=False)
            path = write_report(report, Path(tmp))
            how = what_to_post(report, run)
            text = post_text(report, f"**{run.label}**", how)
            print(text)
            if not how.post:
                print("\nWould not be posted: nothing new since the last post.")
            print(f"\nDRY RUN: report rendered ({path.stat().st_size} bytes, discarded); no Discord, no decisions.")
    else:
        report = run_tracked(league, me, cfg.year, now)
        path = write_report(report)
        record_full_run(now)
        how = what_to_post(report, run)
        text = post_text(report, f"**{run.label}**", how)
        print(text)
        print(f"\nWrote {path}")
        if not how.post:
            print("Discord: not posted (nothing new since the last post).")
        elif notify:
            print(send(text, attach=path if run.kind == POST_FINAL else None)[1])
            mark_posted(report, datetime.now(), how=how)
    print(f"{run.kind} run took {time.monotonic() - t0:.0f}s (window: {report.win.phase}, "
          f"target period {report.win.target_period})")


def what_to_post(report, run: PlannedRun) -> Recheck:
    """A pre-lock re-check, and a re-run because one of our players' status changed (`note`), post only what is new."""
    if run.kind == PRE_LOCK or (run.kind == RECOMPUTE and run.note and is_engine(report)):
        return recheck(report, RunState.load(), last_call=run.kind == PRE_LOCK)
    return Recheck(True)


def rollover_pending(cfg, session: dict, now: datetime) -> bool:
    """Matchup boundary, before ESPN's overnight rollover: the post-final run waits (core.run_schedule)."""
    from core.schedule import remaining_matchup_periods
    from core.timing import slate
    league, _ = load(cfg, session)
    s = slate(league, league.scoringPeriodId)
    anchor = s.first_tip.date() if s.tips else now.date()
    return waits_for_rollover(decision_window(league, now).target_period, remaining_matchup_periods(league, anchor))


def show_plan(plan: list[PlannedRun], st: RunState, now: datetime, league) -> None:
    w = decision_window(league, now)
    print(f"Now {now:%a %b %d %H:%M} {tz_label()}: {w.describe(now)}")
    if rollover_pending(None, {"league": league, "me": None}, now):
        print("Matchup boundary: ESPN hasn't rolled to the next matchup yet; the post-final run waits for it.")
    today = league_day(now)
    for day in (today, today + timedelta(days=1)):
        runs = runs_on(plan, day)
        print(f"\nRuns on {day:%a %b %d} ({len(runs)}):")
        for r in runs:
            mark = st.done.get(r.key) or ("past" if r.until <= now else "due now" if r.at <= now else "planned")
            tips = ", ".join(f"{t:%H:%M}" for t in r.tips) if r.kind == PRE_LOCK else \
                f"{len(r.tips)} tip(s), last {r.tips[-1]:%H:%M}"
            print(f"- {r.at:%H:%M} {r.kind:<10} period {r.period}  [{tips}]  until {r.until:%H:%M}  ({mark})")
    nxt = next_run(plan, now, set(st.done))
    print(f"\nNext: {nxt.at:%a %H:%M} {nxt.label}" if nxt else "\nNext: none planned")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true", help="print today's planned runs (live slate) and exit")
    ap.add_argument("--run", choices=[PRE_LOCK, POST_FINAL], help="do one run of this type now")
    ap.add_argument("--dry-run", action="store_true", help="no Discord, no decisions, no state; report discarded")
    ap.add_argument("--no-notify", action="store_true", help="skip the Discord post")
    a = ap.parse_args()
    now = datetime.now()
    session: dict = {}
    rc = due_check(a, now, session)
    if not (a.plan or a.run or a.dry_run):
        record_tick(session)
    return rc


def record_tick(session: dict) -> None:
    """The engine's recorder (engine/recorder.py): post-final and pre-lock snapshots of injury tags, return dates,
    % rostered, ESPN projections, news and box scores into cache/engine.db. Never sinks the game-night run."""
    try:
        from engine import recorder, store
        with store.opened() as con:
            recorder.tick(con, datetime.now(), lambda: load(load_config(), session)[0])
    except NETWORK_ERRORS as e:
        print(f"{datetime.now():%a %H:%M} recorder: network error ({type(e).__name__}); retrying at the next check.")
    except Exception as e:  # noqa: BLE001 - the recorder must never break the scheduled runs
        print(f"{datetime.now():%a %H:%M} recorder failed: {type(e).__name__}: {e}")


def due_check(a, now: datetime, session: dict) -> int:
    try:
        cfg = load_config()
        st = RunState.load()
        if a.plan or a.run or not st.plan_fresh(now):
            league, _ = load(cfg, session)
            plan = plan_for(league)
            if not a.dry_run:
                st.set_plan(plan, now)
                st.save(now)
        else:
            plan = st.runs()

        if a.plan:
            show_plan(plan, st, now, session["league"])
            return 0

        if a.run:
            run = min((r for r in plan if r.kind == a.run), key=lambda r: abs(r.at - now), default=None) \
                or PlannedRun(a.run, now, now, session["league"].scoringPeriodId, (now,))
            print(f"{now:%H:%M} manual {a.run} run (nearest planned: {run.at:%a %H:%M})")
            execute(cfg, run, now, session, not (a.no_notify or a.dry_run), a.dry_run)
            return 0

        run, passed = select_run(plan, now, set(st.done), st.last_full_at())
        if run is None and st.recompute_pending:   # the alert poll deferred its re-run after a match
            run = PlannedRun(RECOMPUTE, now, now, session["league"].scoringPeriodId if session else 0, (now,),
                             note=st.recompute_reason or "")
        for r in passed:
            st.done[r.key] = "covered" if run is None else f"passed over at {now:%H:%M}"
        if run is None:
            if passed and not a.dry_run:
                print(f"{now:%H:%M} {len(passed)} due run(s) covered by the full run at {st.last_full[11:16]}.")
                st.save(now)
            return 0
        waiting = run.kind == POST_FINAL and rollover_pending(cfg, session, now)
        if a.dry_run:
            print(f"{now:%H:%M} would run: {run.label} (planned {run.at:%H:%M}, until {run.until:%H:%M})"
                  + (" -- waiting for ESPN's matchup rollover" if waiting else ""))
            return 0
        if waiting:
            st.save(now)
            print(f"{now:%H:%M} post-final run waits: ESPN hasn't rolled to the next matchup yet (retry in 5 min).")
            return 0
        load(cfg, session)    # network first: a run marked "started" that can't reach ESPN would be lost for good
        if run.kind == RECOMPUTE:
            st.recompute_pending = False
            st.recompute_reason = None
        else:
            st.done[run.key] = f"started {now:%H:%M}"     # before running: a crash never loops every 5 min
        st.save(now)
        if run.kind == RECOMPUTE:
            print(f"===== {now:%a %b %d %H:%M} {run.label}")
            execute(cfg, run, now, session, not a.no_notify, False)
            return 0
        print(f"===== {now:%a %b %d %H:%M} {run.label}")
        execute(cfg, run, now, session, not a.no_notify, False)
        st = RunState.load()
        st.done[run.key] = f"ran {now:%H:%M}"
        st.save(datetime.now())
        return 0
    except (IndexError, KeyError):
        raise                                   # bugs: keep the traceback in the log
    except NETWORK_ERRORS as e:                 # no network (PC just woke, ESPN down): the next 5-min check retries
        print(f"{datetime.now():%a %H:%M} network error ({type(e).__name__}); nothing run, retrying at the next check.")
        return 0
    except (ConfigError, ESPNAuthError, LookupError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
