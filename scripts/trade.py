"""Trade analyst. Read-only: evaluates a trade you name, or suggests fair targets. Never sends offers.

  python scripts/trade.py                                          # the engine's ideas (engine/trades.py): fair, help our lineup
  python scripts/trade.py --give "Jalen Suggs" --get "Naz Reid"
  python scripts/trade.py --give "A,B" --get "C" --team "Team A"   # team inferred if omitted
  python scripts/trade.py --old [--give ... --get ...]             # the older analyst (agents/trade_analyst.py)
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
from core.timing import decision_window, roster_window  # noqa: E402


clock = datetime.now


def names(s: str) -> list[str]:
    return [x.strip() for x in s.split(",") if x.strip()]


def engine_report(league, me, now, give: list[str], get: list[str], team: str | None) -> int:
    """The engine's trade ideas, or its verdict on a trade you name (engine/trades.py)."""
    from engine import desk, store, trades
    named = bool(give or get)
    with store.opened() as con:
        d = desk.look(con, league, me, now)
        plan = d.trades(suggestions=not named)
    for n in d.inj.problems + d.notes:
        print(f"note: {n}")
    for n in plan.notes:
        print(n)
    if plan.market is None:
        return 0
    print(f"\n== Engine trades for period {plan.target_period} ({plan.day}), stats through {plan.stats_through}; "
          f"{plan.terms} ==")
    if named:
        try:
            tid = next((t for t, n in plan.names.items() if n == team), None)
            if team and tid is None:
                raise LookupError(f"no team called {team}")
            if not (give and get):
                raise LookupError("name at least one player in --give and one in --get")
            out = [plan.find(n, plan.me)[1].player_id for n in give]
            found = [plan.find(n, tid) for n in get]
            if len({t for t, _ in found}) != 1 or found[0][0] == plan.me:
                raise LookupError("--get must name players of one other team")
            ev = trades.evaluate(plan.market, plan.me, found[0][0], out, [a.player_id for _, a in found])
        except LookupError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return 1
        print(f"\nTrade with {plan.names[ev.them.team]}: give {', '.join(give)}, get {', '.join(get)}")
        for line in trades.lines(ev, plan.names[ev.them.team]) + plan.checks(ev):
            print(f"  {line}")
        return 0
    props = plan.proposals()
    if not props:
        print("\nNo fair trade found that helps our lineup on projection and actual form and that they could take.")
    for i, p in enumerate(props, 1):
        print(f"\n--- Engine trade idea {i} [{p.id}]: {p.title} ---")
        print(f"  Why: {p.why}")
        print(f"  This matchup: {p.week_fp:+.1f} FP. After it, through the fantasy final: {p.ros_fp:+.0f} FP (lineup gain).")
        print(f"  We give up: {p.give_up}")
        print(f"  How: {p.how}")
        for c in p.checks:
            print(f"  {c}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--give", help="our players, comma-separated")
    ap.add_argument("--get", help="their players, comma-separated")
    ap.add_argument("--team", help="other team (inferred from --get if omitted)")
    ap.add_argument("--old", action="store_true", help="the older analyst (agents/trade_analyst.py)")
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
    print(f"Trade analyst - {me.team_name} - {now:%a %b %d %H:%M} {tz_label()}")
    print(lineup_win.describe(now))
    if win.rosters_locked:
        print(win.describe(now))

    if not args.old:
        code = engine_report(league, me, now, names(args.give or ""), names(args.get or ""), args.team)
        print("\nNo offers were sent. Nothing executes without your explicit approval.")
        return code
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
