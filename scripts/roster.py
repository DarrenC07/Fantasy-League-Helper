"""Print my roster valued under league scoring. Read-only."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tabulate import tabulate  # noqa: E402

from core.config import ConfigError, load_config  # noqa: E402
from core.espn_client import ESPNAuthError, get_league, get_my_team  # noqa: E402
from core.models import PlayerView  # noqa: E402


def fmt(x, nd=1):
    return "-" if x is None else f"{x:.{nd}f}"


def main() -> int:
    try:
        cfg = load_config()
        league = get_league(cfg)
        team = get_my_team(league, cfg)
    except (ConfigError, ESPNAuthError, LookupError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    players = [PlayerView.from_espn(p, cfg.year) for p in team.roster]
    players.sort(key=lambda v: (v.slot == "IR", -(v.fpg_season or 0)))

    rows = [[v.name, v.pro_team, "/".join(v.eligible), v.slot, v.injury, v.gp, fmt(v.mpg),
             fmt(v.fpg_season), fmt(v.fpg_l15), fmt(v.fpg_proj), fmt(v.fpm_l15, 2),
             fmt(v.espn_avg) + (" !" if v.mismatch else "")] for v in players]
    print(f"{team.team_name}  ({team.wins}-{team.losses})  roster: {len(players)}/17\n")
    print(tabulate(rows, headers=["Player", "Tm", "Pos", "Slot", "Status", "GP", "MPG",
                                  "FP/G", "FP/G L15", "FP/G Proj", "FP/min L15", "ESPN avg"],
                   colalign=("left", "left", "left", "left", "left", "right")))
    if any(v.mismatch for v in players):
        print("\n! our FP/G differs from ESPN's applied avg by >0.5: check stat mapping.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
