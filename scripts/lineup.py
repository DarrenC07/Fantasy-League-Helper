"""Lineup optimizer report. Read-only: formats agents.lineup_optimizer output, never sets a lineup."""
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.formatting import lineup_lines, week_lines  # noqa: E402
from agents.league_watcher import week_projection  # noqa: E402
from agents.lineup_optimizer import plan_lineup  # noqa: E402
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
    print(f"{me.team_name} - {now:%a %b %d %H:%M} {tz_label()}")
    print(win.describe(now))
    print(f"Stats final through period {win.stats_final_through}"
          + ("" if win.phase == "stats_final" else " (tonight's numbers are partial: don't judge players on them yet)"))

    plan = plan_lineup(league, me, cfg.year, win, now)
    print()
    for line in lineup_lines(plan):
        print(f"== {line} ==" if line.startswith("Lineup for period") else line)
    prop = plan.proposal()
    if prop:
        print(f"Proposal id: {prop.id}")

    print()
    wl = week_lines(week_projection(league, me, cfg.year, win, now))
    print(f"== {wl[0]} ==")
    for line in wl[1:]:
        print(line)
    print("\nNo changes were made. Lineup moves above are proposals only.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
