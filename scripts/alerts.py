"""Real-time league alerts: poll ESPN's activity feed, post new moves to Discord. Read-only toward ESPN.

  python scripts/alerts.py                 # loop: every ~5 min, 7 AM - 1 AM league time (league.toml timezone, default ET), backs off on ESPN errors
  python scripts/alerts.py --once          # one poll (for a scheduler); respects hours + back-off state
  python scripts/alerts.py --once --no-notify --force   # print instead of posting, ignore the hours

Each poll also runs action tracking (agents/action_tracker.py): our ESPN moves vs the open proposals. After a
match it cancels conflicting proposals and re-runs the agents (new report + proposals), posted to Discord.

Back-off state lives in cache/alerts_state.json, seen ids in cache/seen_tx.json (both gitignored).
"""
import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.action_tracker import track_and_recompute  # noqa: E402
from agents.formatting import tracking_lines  # noqa: E402
from agents.live_alerts import POLL_SECONDS, Backoff, in_active_hours, poll  # noqa: E402
from core.config import ConfigError, load_config  # noqa: E402
from core.league_settings import tz_label  # noqa: E402
from core.espn_client import ESPNAuthError, get_league, get_my_team  # noqa: E402
from agents.orchestrator import is_engine, mark_alerted, mark_posted, rerun_text  # noqa: E402
from core.notify import send  # noqa: E402

REFRESH_MINUTES = 60   # rebuild the League (rosters, player names) at least this often
TASK_LIMIT_S = 600     # the scheduled task's time limit (scripts/install_alerts_task.ps1: 10 min)
RECOMPUTE_RESERVE_S = 300   # start a re-run after a match only with this much of the limit left (live: see roadmap)
STARTED = time.monotonic()


def out(text: str, notify: bool) -> None:
    print(text)
    if notify:
        print(send(text)[1])


def run_once(cfg, state: Backoff, notify: bool, force: bool, session: dict) -> None:
    now = datetime.now()
    if not force and not in_active_hours(now):
        return
    if not state.ready(now):
        return

    def refresh():
        session["league"] = get_league(cfg)
        session["me"] = get_my_team(session["league"], cfg)
        session["at"] = datetime.now()
        return session["league"], session["me"]

    try:
        if "league" not in session or (now - session["at"]).total_seconds() > REFRESH_MINUTES * 60:
            refresh()
        res = poll(session["league"], session["me"], cfg.year, now, refresh=refresh,
                   time_left=lambda: TASK_LIMIT_S - (time.monotonic() - STARTED))
    except (ConfigError, ESPNAuthError) as e:
        state.save()
        raise SystemExit(f"ERROR: {e}")
    except Exception as e:  # noqa: BLE001 - ESPN/network errors: back off, report the type only
        session.pop("league", None)
        if state.fail(now):
            out(f"League alerts: ESPN polling failing since {state.since[11:16]} {tz_label()} ({type(e).__name__}). "
                f"Backing off (next try in {state.delay() // 60} min); I'll say when it recovers.", notify)
        else:
            print(f"{now:%H:%M} poll failed ({type(e).__name__}); retry after {state.next_at}")
        state.save()
        return
    if state.ok(now):
        out("League alerts: ESPN polling recovered.", notify)
    state.save()
    if res.seeded:
        print(f"{now:%H:%M} first run: recorded the current feed, nothing posted.")
    for m in res.messages:
        out(m, notify)
    if notify and res.starter is not None:
        mark_alerted(res.starter, now)
    if not res.messages:
        print(f"{now:%H:%M} no new league moves.")
    if res.rerun:
        print(f"{now:%H:%M} re-run requested ({res.rerun}): the game-night check runs it within ~5 min.")
    track(cfg, now, notify, session, refresh)


def track(cfg, now, notify: bool, session: dict, refresh) -> None:
    """Action tracking after each poll: log taken / not taken; after a match, cancel conflicts and re-run."""
    def can_recompute() -> bool:
        return time.monotonic() - STARTED < TASK_LIMIT_S - RECOMPUTE_RESERVE_S

    try:
        rep, daily = track_and_recompute(session["league"], session["me"], cfg.year, now, refresh=refresh,
                                         can_recompute=can_recompute)
    except Exception as e:  # noqa: BLE001 - tracking must never stall the alerts
        print(f"{now:%H:%M} action tracking failed ({type(e).__name__})")
        return
    if rep.recompute_s is not None:
        print(f"{now:%H:%M} re-run after a tracked move took {rep.recompute_s:.0f}s "
              f"(poll total {time.monotonic() - STARTED:.0f}s of {TASK_LIMIT_S}s)")
    if rep.deferred:
        print(f"{now:%H:%M} re-run deferred to the next full run (no time left in this task run)")
    if not rep.entries:
        return
    text = "Action tracking:\n" + "\n".join(f"- {x}" for x in tracking_lines(rep, short=True))
    if daily is not None:
        text = rerun_text(text, daily)
    post = notify and bool(rep.by("taken") or rep.by("cancelled"))      # expiries: log only
    out(text, post)
    if post and daily is not None and is_engine(daily):                 # the next re-check has nothing to repeat
        mark_posted(daily, now)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="one poll, then exit")
    ap.add_argument("--no-notify", action="store_true", help="print instead of posting to Discord")
    ap.add_argument("--force", action="store_true", help="poll outside 7 AM - 1 AM league time")
    args = ap.parse_args()
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    session: dict = {}
    while True:
        state = Backoff.load()
        if args.force:
            state.last_poll = None
        run_once(cfg, state, not args.no_notify, args.force, session)
        if args.once:
            return 0
        time.sleep(min(state.delay(), POLL_SECONDS) if state.failures == 0 else 60)


if __name__ == "__main__":
    sys.exit(main())
