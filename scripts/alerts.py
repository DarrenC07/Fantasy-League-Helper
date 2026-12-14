"""Real-time league alerts: poll ESPN's activity feed, post new moves to Discord. Read-only toward ESPN.

  python scripts/alerts.py                 # loop: every ~5 min, 7 AM - 1 AM league time (league.toml timezone, default ET), backs off on ESPN errors
  python scripts/alerts.py --once          # one poll (for a scheduler); respects hours + back-off state
  python scripts/alerts.py --once --no-notify --force   # print instead of posting, ignore the hours

Back-off state lives in cache/alerts_state.json, seen ids in cache/seen_tx.json (both gitignored).
"""
import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.live_alerts import POLL_SECONDS, Backoff, in_active_hours, poll  # noqa: E402
from core.config import ConfigError, load_config  # noqa: E402
from core.league_settings import tz_label  # noqa: E402
from core.espn_client import ESPNAuthError, get_league, get_my_team  # noqa: E402
from core.notify import send  # noqa: E402

REFRESH_MINUTES = 60   # rebuild the League (rosters, player names) at least this often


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
        res = poll(session["league"], session["me"], cfg.year, now, refresh=refresh)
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
    if not res.messages:
        print(f"{now:%H:%M} no new league moves.")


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
