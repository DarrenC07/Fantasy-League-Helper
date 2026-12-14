"""Action tracking, one pass: our ESPN moves vs the open proposals. Read-only toward ESPN.

  python scripts/track.py              # log taken / not taken / cancelled to reports/decisions.jsonl
  python scripts/track.py --dry-run    # show what would be logged; writes nothing
  python scripts/track.py --dry-run --reports DIR --cache DIR --moves   # other proposal files; list our moves

The alert poll and the daily run do this on their own (and re-run the agents after a match); this script is
for checking by hand. It never re-runs the agents.
"""
import argparse
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.action_tracker import CACHE, fetch_feed, own_text, parse_events, run_tracking  # noqa: E402
from agents.formatting import tracking_lines  # noqa: E402
from core.config import ConfigError, load_config  # noqa: E402
from core.espn_client import ESPNAuthError, get_league, get_my_team  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print only; write no decisions and no state")
    ap.add_argument("--reports", type=Path, help="folder with the *.proposals.json files (default reports/)")
    ap.add_argument("--cache", type=Path, help="tracking state folder (default cache/; dry runs use an empty one "
                                               "when --reports is given)")
    ap.add_argument("--moves", action="store_true", help="also list our roster moves from the feed (last 7 days)")
    a = ap.parse_args()
    try:
        cfg = load_config()
        league = get_league(cfg)
        me = get_my_team(league, cfg)
    except (ConfigError, ESPNAuthError, LookupError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    now = datetime.now()
    topics = fetch_feed(league)
    with tempfile.TemporaryDirectory() as tmp:
        cache = a.cache or (Path(tmp) if a.dry_run and a.reports else CACHE)
        rep = run_tracking(league, me, now, a.reports, cache, write=not a.dry_run, topics=topics)
    if a.moves:
        from agents.action_tracker import group_own_moves
        evs = [e for e in parse_events(topics, me.team_id) if (now - e.when).days < 7]
        print("Our roster moves (ESPN feed, last 7 days):")
        for g in group_own_moves(evs):
            print(f"- {own_text(g, league.player_map)}")
        print()
    print(f"{'DRY RUN: ' if a.dry_run else ''}{len(rep.entries)} decision(s), {len(rep.open)} proposal(s) still open.")
    for line in tracking_lines(rep):
        print(f"- {line}")
    if rep.recompute and not a.dry_run:
        print("\nA move matched: run scripts/daily.py to recompute the proposals (the alert poll does it on its own).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
