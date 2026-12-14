"""Player check: consistency (game-by-game FP under our scoring) + recent ESPN news.

Default set: our roster (incl. IR) + the scout's top candidates. Or pass names as arguments.
Read-only.
"""
import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tabulate import tabulate  # noqa: E402

from agents.news_monitor import recent_news  # noqa: E402
from agents.waiver_scout import scout_moves  # noqa: E402
from core.config import ConfigError, load_config  # noqa: E402
from core.league_settings import tz_label  # noqa: E402
from core.consistency import BUST_GAME, GOOD_GAME, consistency, game_log  # noqa: E402
from core.espn_client import ESPNAuthError, get_league, get_my_team  # noqa: E402
from core.timing import decision_window  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="*", help="player names (default: roster + scout top candidates)")
    ap.add_argument("--candidates", type=int, default=5)
    ap.add_argument("--days", type=int, default=10, help="news lookback")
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
    from agents import adjustments, web_news
    web_news.activate(now)          # RotoWire + NBC items merge into the news below
    for e in web_news.LAST_ERRORS:
        print(f"note: {e}", file=sys.stderr)
    adj = adjustments.activate(league, win, now)   # availability / role / rest
    role = {}
    if args.names:
        ids = []
        for n in args.names:
            p = league.player_info(name=n)
            if not p:
                print(f"not found: {n}", file=sys.stderr)
                continue
            ids.append(p.playerId)
            role[p.playerId] = "named"
    else:
        ids = [p.playerId for p in me.roster]
        role = {p.playerId: ("IR" if p.lineupSlot == "IR" else "roster") for p in me.roster}
        moves, _, _, _ = scout_moves(league, me, cfg.year, win, now)
        for m in moves[:args.candidates]:
            if m.add.player_id not in role:
                ids.append(m.add.player_id)
                role[m.add.player_id] = f"candidate (drop {m.drop.name})"

    players = league.player_info(playerId=ids, include_news=True)
    players = players if isinstance(players, list) else [players]
    print(f"Player check - {now:%a %b %d %H:%M} {tz_label()} - stats final through period {win.stats_final_through}")
    print(f"Good game >= {GOOD_GAME:.0f} FP, bust < {BUST_GAME:.0f} FP. FP/pt = fantasy pts per real point "
          f"(>1.0 means value beyond scoring).\n")

    rows, mismatches = [], 0
    for p in players:
        log = [g for g in game_log(p, cfg.year) if g.period <= win.stats_final_through]
        mismatches += sum(1 for g in log if g.espn_fp is not None and abs(g.fp - g.espn_fp) > 0.01)
        c = consistency(log)
        if not c:
            rows.append([p.name, role.get(p.playerId, ""), 0] + ["-"] * 11)
            continue
        ppg = sum(g.pts for g in log) / len(log)
        rows.append([p.name, role.get(p.playerId, ""), c.games, f"{ppg:.1f}", f"{c.mean:.1f}", f"{c.median:.1f}",
                     f"{c.floor:.0f}-{c.ceiling:.0f}", f"{c.cv:.2f}", f"{c.good_rate:.0%}", f"{c.bust_rate:.0%}",
                     f"{c.fp_per_pt:.2f}", f"{c.last5:.1f}", f"{c.min_last5:.0f}/{c.min_season:.0f}", c.label])
    rows.sort(key=lambda r: (r[1] != "roster", r[1] == "IR", -float(r[4]) if r[4] != "-" else 0))
    print(tabulate(rows, headers=["Player", "Role", "GP", "PPG", "FP/G", "Median", "Floor-Ceil", "CV",
                                  f">={GOOD_GAME:.0f}", f"<{BUST_GAME:.0f}", "FP/pt", "Last5", "MIN L5/Szn",
                                  "Consistency"]))
    print(f"\nPer-game FP cross-check vs ESPN applied totals: "
          f"{'all match' if not mismatches else f'{mismatches} MISMATCHES - check scoring map'}")

    print("\n== Projection adjustments (rest-of-season value change from the target day) ==")
    for p in players:
        r = adj.records.get(p.name)
        if r is None:
            print(f"{p.name}: not rostered or in the FA pool, no adjustment computed")
            continue
        print(f"{p.name}: ROS value {r.change:+.0%}")
        for line in r.lines:
            print(f"  {line}")

    print(f"\n== News, last {args.days} days (ESPN + RotoWire + NBC, deduped; flags: injury / role / roster) ==")
    for p in players:
        items = recent_news(p, days=args.days, now=now)
        flagged = [i for i in items if i.flags]
        if not flagged:
            continue
        print(f"\n{p.name} [{role.get(p.playerId, '')}] - status {p.injuryStatus}")
        for i in flagged[:4]:
            print(f"  {i.published:%b %d} {i.source} [{','.join(sorted(i.flags))}] {i.text(230)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
