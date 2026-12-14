"""Daily run: all agents -> reports/YYYY-MM-DD.md (+ .proposals.json) -> Discord summary. Read-only."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.orchestrator import run_daily, summary_text, write_report  # noqa: E402
from core.config import ConfigError, load_config  # noqa: E402
from core.espn_client import ESPNAuthError, get_league, get_my_team  # noqa: E402
from core.notify import send  # noqa: E402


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

    report = run_daily(league, me, cfg.year)
    path = write_report(report)
    print(summary_text(report))
    print(f"\nWrote {path}")
    if not args.no_notify:
        print(send(summary_text(report), attach=None if args.no_attach else path)[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
