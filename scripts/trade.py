"""Trade analyst. Read-only: evaluates a trade you name, or suggests fair targets. Never sends offers.

  python scripts/trade.py                                  # suggestions (fair, help our lineup)
  python scripts/trade.py --give "Jalen Suggs" --get "Naz Reid"
  python scripts/trade.py --give "A,B" --get "C" --team "Team A"   # team inferred if omitted
"""
import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.trade_analyst import (describe, eval_lines, evaluate_trade, league_contexts,  # noqa: E402
                                  run_trades, team_by_player)
from core.config import ConfigError, load_config  # noqa: E402
from core.league_settings import tz_label  # noqa: E402
from core.espn_client import ESPNAuthError, get_league, get_my_team  # noqa: E402
from core.timing import decision_window  # noqa: E402


def names(s: str) -> list[str]:
    return [x.strip() for x in s.split(",") if x.strip()]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--give", help="our players, comma-separated")
    ap.add_argument("--get", help="their players, comma-separated")
    ap.add_argument("--team", help="other team (inferred from --get if omitted)")
    args = ap.parse_args()
    try:
        cfg = load_config()
        league = get_league(cfg)
        me = get_my_team(league, cfg)
    except (ConfigError, ESPNAuthError, LookupError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    now = datetime.now()
    win = decision_window(league, now)
    print(f"Trade analyst - {me.team_name} - {now:%a %b %d %H:%M} {tz_label()}")
    print(win.describe(now))

    if args.give or args.get:
        give, get = names(args.give or ""), names(args.get or "")
        ctx, fctx, _ = league_contexts(league, cfg.year, win, now)
        team = args.team or (team_by_player(ctx, get[0]) if get else None)
        if not team:
            print("ERROR: say --team, or name at least one player in --get.", file=sys.stderr)
            return 1
        try:
            ev = evaluate_trade(ctx, me.team_name, team, give, get, fctx)
        except LookupError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        print(f"\nTrade with {team}: {describe(ev)}")
        for line in eval_lines(ev):
            print(f"  {line}")
    else:
        rep = run_trades(league, me, cfg.year, win, now)
        for n in rep.notes:
            print(n)
        if not rep.proposals:
            print("\nNo fair trade found that helps our lineup on projection and actual form.")
        for i, p in enumerate(rep.proposals, 1):
            print(f"\n--- Trade idea {i} [{p.id}]: {p.title} ---")
            print(f"  Why: {p.why}")
            print(f"  This week: {p.week_fp:+.1f} FP. Rest of season: {p.ros_fp:+.0f} FP (lineup gain).")
            print(f"  We give up: {p.give_up}")
            for c in p.checks:
                print(f"  {c}")
    print("\nNo offers were sent. Nothing executes without your explicit approval.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
