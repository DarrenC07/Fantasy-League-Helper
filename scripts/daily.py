"""Daily run: action tracking -> all agents -> reports/YYYY-MM-DD.md (+ .proposals.json) -> Discord summary.

Tracking first (agents/action_tracker.py): our ESPN moves vs the open proposals, logged to reports/decisions.jsonl.
This run is then the recompute after any match. Read-only toward ESPN. The game-night runs (scripts/game_night.py)
use the same flow (`orchestrator.run_tracked`).
"""
import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.orchestrator import run_tracked, summary_text, write_report  # noqa: E402
from core.config import ConfigError, load_config  # noqa: E402
from core.espn_client import ESPNAuthError, get_league, get_my_team  # noqa: E402
from core.notify import send  # noqa: E402
from core.run_schedule import record_full_run  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-notify", action="store_true", help="skip the Discord post")
    ap.add_argument("--no-attach", action="store_true", help="post the summary only, without the report file")
    args = ap.parse_args()
    try:
        cfg = load_config()
        league = get_league(cfg)
        me = get_my_team(league, cfg)
    except (ConfigError, ESPNAuthError, LookupError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    now = datetime.now()
    report = run_tracked(league, me, cfg.year, now)
    path = write_report(report)
    record_full_run(now)
    print(summary_text(report))
    print(f"\nWrote {path}")
    if not args.no_notify:
        print(send(summary_text(report), attach=None if args.no_attach else path)[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
