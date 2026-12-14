"""Waiver / streaming scout report. Read-only: formats agents.waiver_scout.run_scout output.

Every proposal is double-checked against the player's actual game log under our scoring
(consistency, not PPG) and his recent news before it is shown.
"""
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.formatting import TABLE_NOTE, recommendation, scout_summary_lines, scout_table  # noqa: E402
from agents.waiver_scout import run_scout  # noqa: E402
from core.config import ConfigError, load_config  # noqa: E402
from core.league_settings import tz_label  # noqa: E402
from core.espn_client import ESPNAuthError, get_league, get_my_team  # noqa: E402
from core.timing import decision_window  # noqa: E402

def main() -> int:
    try:
        cfg = load_config()
        league = get_league(cfg)
        me = get_my_team(league, cfg)
    except (ConfigError, ESPNAuthError, LookupError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    now = datetime.now()
    win = decision_window(league, now)
    print(f"Waiver/streaming scout - {me.team_name} - {now:%a %b %d %H:%M} {tz_label()}")
    print(win.describe(now))
    rep = run_scout(league, me, cfg.year, win, now)
    for line in scout_summary_lines(rep):
        print(line)
    if rep.shown:
        print()
        print(scout_table(rep))
        print(TABLE_NOTE)

    print()
    rec = recommendation(rep)
    if rec:
        print(rec)
    for i, p in enumerate(rep.proposals, 1):
        print(f"--- Proposal {i} [{p.id}]: {p.title} ---")
        print(f"  How: {p.how}")
        print(f"  Why: {p.why}")
        print(f"  This week: {p.week_fp:+.1f} FP to our best lineup. Rest of season: {p.ros_fp:+.0f} raw FP.")
        print(f"  We give up: {p.give_up}")
        for c in p.checks:
            print(f"  {c}")

    if rep.ir_watch:
        print("\n== IR watch (auto-reactivate is OFF; each return needs an active-roster spot = a drop) ==")
        for name, status, line in rep.ir_watch:
            print(f"  {name} ({status}): {line}")
        print("  Lowest expected FP/G on the active roster (first drop candidates when someone returns): "
              + ", ".join(f"{a.name} {a.fp:.1f}" for a in rep.lowest_active))

    print("\nNo changes were made. Nothing executes without your explicit approval.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
