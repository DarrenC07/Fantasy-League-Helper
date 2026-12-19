"""Lineup optimizer report. Read-only: formats the optimizer's output, never sets a lineup.

  python scripts/lineup.py            # the current optimizer (agents/lineup_optimizer.py)
  python scripts/lineup.py --engine   # the rebuilt engine's lineup (engine/lineup.py), for side-by-side checks
"""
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


def engine_report(league, me, win, now) -> None:
    """The engine's plan (engine/lineup.py): outlook per player, the lineup, the moves and the proposal."""
    from engine import store
    from engine.lineup import plan_live
    with store.opened() as con:
        plan = plan_live(con, league, me, win, now)
    names = {c.player_id: c.name for c in plan.cands}
    print(f"\n== Engine lineup for period {plan.target_period} ({plan.day}), stats through {plan.stats_through} ==")
    print(f"{'player':<24}{'slot':>5}{'->':>4}{'P(plays)':>10}{'proj':>7}{'exp':>7}{'floor':>7}  source")
    rows = sorted(plan.cands, key=lambda c: (c.player_id not in plan.best.starters, -c.ev))
    for c in rows:
        o = plan.outlooks[c.player_id]
        to = plan.best.starters.get(c.player_id, "BE")
        src = (o.avail.source if o.avail else "no game") + (" [locked]" if c.locked else "")
        fl = f"{o.floor:.1f}" if o.floor is not None else "-"
        print(f"{names[c.player_id][:23]:<24}{c.current_slot:>5}{to:>4}{o.p:>10.2f}{o.fp:>7.1f}{c.ev:>7.1f}{fl:>7}  {src}")
    print(f"Expected FP: current {plan.current_ev:.1f} -> engine {plan.best.ev:.1f}")
    prop = plan.proposal()
    if prop:
        print(f"Proposal: {prop.title}\n  {prop.why}\n  closes {prop.closes_at:%a %H:%M}" if prop.closes_at
              else f"Proposal: {prop.title}")
        for ch in prop.checks:
            print(f"  check: {ch}")
    else:
        print("No changes: ESPN's lineup is already the engine's best.")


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

    if "--engine" in sys.argv:
        engine_report(league, me, win, now)
        print("\nNo changes were made. Lineup moves above are proposals only.")
        return 0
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
