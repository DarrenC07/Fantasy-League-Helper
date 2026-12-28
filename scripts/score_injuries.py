"""Score the injury inputs as they are used (engine/injury_fit.py): the chance to play tonight with and without the official
report, and for the days ahead with and without the absence curve. Prints only; Brier score, below 0 = the new one is better.

  python scripts/score_injuries.py                                  # the last two weeks before the reserved ones
  python scripts/score_injuries.py --from 2026-11-30 --to 2026-12-27
  python scripts/score_injuries.py --holdout --phase G              # the reserved weeks: once, when all are final
"""
import argparse
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import backtest as bt  # noqa: E402
from engine import injury_fit as fit  # noqa: E402
from engine import store  # noqa: E402
from engine.availability import StreakTable  # noqa: E402
from engine.history import History, day_before  # noqa: E402
from engine.injuries import InjuryTags  # noqa: E402
from engine.news_tags import NewsTags  # noqa: E402
from scripts.fit_availability import diff  # noqa: E402

SCOPES = (("all", lambda o: True), ("15+", lambda o: o.tier), ("under 15", lambda o: not o.tier))


def main() -> int:
    ap = argparse.ArgumentParser()
    last_open = day_before(min(bt.RESERVED_WEEKS)) if bt.RESERVED_WEEKS else date.today().isoformat()
    ap.add_argument("--from", dest="first", default=(date.fromisoformat(last_open) - timedelta(days=13)).isoformat())
    ap.add_argument("--to", dest="last", default=last_open)
    ap.add_argument("--holdout", action="store_true")
    ap.add_argument("--phase", default="")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    now = datetime.now()
    with store.opened() as con:
        hist = History.load(con, store.load_scoring(con))
        season = max(hist.seasons)
        if a.holdout:
            if not a.phase:
                print("--holdout needs --phase.")
                return 1
            stale = bt.stale_weeks(hist, season, now.date().isoformat())
            weeks = [w for _, w in bt.split_weeks(hist, season, (season,))["holdout"]]
            if stale or set(bt.RESERVED_WEEKS) - set(weeks):
                print(f"Not opened: week(s) {', '.join(stale or bt.RESERVED_WEEKS)} not final in the store yet.")
                return 1
            bt.open_holdout(con, f"{a.phase}-injuries", now, force=a.force)
            a.first, a.last = min(weeks), (date.fromisoformat(max(weeks)) + timedelta(days=6)).isoformat()
        elif a.last > last_open:
            print(f"Not read: the weeks of {', '.join(bt.RESERVED_WEEKS)} are kept for the next holdout.")
            return 1
        table = StreakTable.fit(hist, tuple(s for s in hist.seasons if s < season), curve=True)
        sources = {"news": NewsTags.load(con), "official": InjuryTags.load(con)}
        tonight = {f: fit.nights(hist, table.plain(), sources, season, a.first, a.last, first_tip=f) for f in (True, False)}
        ahead = fit.dated_outs(con, hist, {"old": table.plain(), "curve": table}, season, a.first, a.last)
    print(f"{'holdout' if a.holdout else 'open days'}: {a.first} .. {a.last}")
    for f, obs in tonight.items():
        print(f"\nTonight, 45 min before {'the first tip of the day' if f else 'his own tip'}: official report + news - news alone")
        for name, keep in SCOPES:
            print(f"  {name:<9} {diff(fit.brier_diff([o for o in obs if keep(o)], lambda o: o.p['official'], lambda o: o.p['news']))}")
    print("\nDays ahead, players ESPN had OUT: absence curve from ESPN's date on - back on the date")
    for name, keep in SCOPES:
        print(f"  {name:<9} {diff(fit.brier_diff([o for o in ahead if keep(o)], lambda o: o.p['curve'], lambda o: o.p['old']))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
