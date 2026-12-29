"""Waiver / streaming scout report. Read-only: it proposes, never adds or drops anyone.

  python scripts/scout.py          # the engine's add/drops and IR moves (engine/moves.py), as in the daily posts
  python scripts/scout.py --old    # the older scout (agents/waiver_scout.py)
"""
import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.formatting import TABLE_NOTE, recommendation, scout_summary_lines, scout_table  # noqa: E402
from agents.waiver_scout import run_scout  # noqa: E402
from core.config import ConfigError, load_config  # noqa: E402
from core.league_settings import tz_label  # noqa: E402
from core.espn_client import ESPNAuthError, get_league, get_my_team  # noqa: E402
from core.timing import decision_window, roster_window  # noqa: E402

clock = datetime.now


def engine_report(league, me, now) -> None:
    """The engine's moves (engine/moves.py): ROS weight, acquisitions, ranked moves and proposals."""
    from engine import desk, store
    with store.opened() as con:
        d = desk.look(con, league, me, now)
        plan = d.moves()
    for n in d.inj.problems + d.notes:
        print(f"note: {n}")
    r = plan.result
    print(f"\n== Engine moves for period {plan.target_period} ({plan.day}) through {plan.days[-1]}, stats through "
          f"{plan.stats_through} ==")
    print(f"ROS weight {plan.ros_w:.2f} ({plan.ros_label}); acquisitions "
          + (f"{plan.acq[0]} of {plan.acq[1]} used" if plan.acq else "unlimited")
          + f"; best-lineup expected FP this matchup {r.base_week:.1f}")
    for h in r.healthy_on_ir:
        print(f"  HEALTHY ON IR: {h.name} ({h.tag}) - the IR lock blocks adds until he is activated")
    print(f"{'add':<22}{'drop / to IR':<22}{'score':>7}{'week':>7}{'ROS+':>7}{'ROS-':>7}{'games':>6}")
    for m in r.best_by_add[:10]:
        out = m.drop or m.to_ir
        print(f"{m.add.name[:21]:<22}{(out.name if out else '(open spot)')[:21]:<22}{m.score:>7.1f}{m.week_gain:>7.1f}"
              f"{m.ros_add:>7.0f}{m.drop_cost:>7.0f}{m.add_games:>6}" + ("" if m in r.moves else "  (below bar)"))
    props = plan.proposals()
    for i, p in enumerate(props, 1):
        print(f"--- Engine proposal {i} [{p.id}]: {p.title} ---")
        print(f"  How: {p.how}")
        print(f"  Why: {p.why}")
        print(f"  We give up: {p.give_up}")
        for c in p.checks:
            print(f"  check: {c}")
    if not props:
        print("No engine move clears the bar this window.")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", action="store_true", help="the older scout (agents/waiver_scout.py)")
    ap.add_argument("--engine", action="store_true", help=argparse.SUPPRESS)        # the default now
    args = ap.parse_args(argv)
    try:
        cfg = load_config()
        league = get_league(cfg)
        me = get_my_team(league, cfg)
    except (ConfigError, ESPNAuthError, LookupError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    now = clock()
    lineup_win = decision_window(league, now)
    win = roster_window(league, lineup_win)         # after the day's first tip: the next game day
    print(f"Waiver/streaming scout - {me.team_name} - {now:%a %b %d %H:%M} {tz_label()}")
    print(lineup_win.describe(now))
    if win.rosters_locked:
        print(win.describe(now))
    if not args.old:
        engine_report(league, me, now)
        print("\nNo changes were made. Nothing executes without your explicit approval.")
        return 0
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
