"""The engine's recorder by hand. The scheduled game-night due check (scripts/game_night.py) ticks it every 5 min.

  python scripts/record.py                    # one tick: take whichever snapshot is due (quiet when none)
  python scripts/record.py --plan             # the planned snapshots and which are taken
  python scripts/record.py --now pre_lock     # take a snapshot of this kind now (once per kind and period)
  python scripts/record.py --status           # snapshots, recent runs, row counts

Read-only toward ESPN; writes only cache/engine.db.
"""
import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import load_config  # noqa: E402
from core.espn_client import get_league_retry  # noqa: E402
from engine import recorder, store  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--now", choices=[recorder.POST_FINAL, recorder.PRE_LOCK])
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    now = datetime.now()
    box: dict = {}

    def league():
        if "l" not in box:
            box["l"] = get_league_retry(load_config(), attempts=3, wait_s=20)
        return box["l"]

    with store.opened() as con:
        if a.status:
            for r in con.execute("SELECT kind, period, taken_at, n_players FROM snapshots ORDER BY snap_id DESC "
                                 "LIMIT 10"):
                print(f"snapshot {r[0]:<10} period {r[1]:<4} {r[2]}  players {r[3]}")
            for r in con.execute("SELECT job, started, ok, substr(detail, 1, 160) FROM runs ORDER BY run_id DESC "
                                 "LIMIT 8"):
                print(f"run {r[0]:<24} {r[1]} ok={r[2]} {r[3]}")
            for t, n in store.counts(con).items():
                print(f"{t:<20} {n:>8}")
            return 0
        if a.plan:
            plan = recorder.plan_for(league())
            recorder.save_plan(con, plan, now)
            done = recorder.done_keys(con)
            for d in plan:
                mark = "taken" if (d.kind, d.season, d.period) in done else (
                    "due now" if d.at <= now < d.until else "past" if d.until <= now else "planned")
                print(f"{d.kind:<10} period {d.period:<4} {d.at:%a %b %d %H:%M} until {d.until:%a %H:%M}  ({mark})")
            return 0
        out = recorder.tick(con, now, league, force=a.now)
        if not out and not a.now:
            print("Nothing due.")
        elif not out:
            print("Already taken for this period.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
