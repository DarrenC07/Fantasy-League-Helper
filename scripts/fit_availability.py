"""How often players with each injury status play, and how long absences run (engine/injury_fit.py). Prints only.

  python scripts/fit_availability.py                     # every final day before the weeks kept for the next holdout
  python scripts/fit_availability.py --until 2026-12-06 --split 2026-11-30

--split: rates fitted before that day are scored on the days from it on. A rate needs 60 player-games
(engine/availability.MIN_CELL); below that the old value stays. The values in use are the constants in engine/injuries.py.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import injury_fit as fit  # noqa: E402
from engine import store  # noqa: E402
from engine.availability import DEFAULT_OUT_DAYS, MIN_CELL, STATUS_PRIOR, StreakTable  # noqa: E402
from engine.backtest import RESERVED_WEEKS  # noqa: E402
from engine.history import History, day_before  # noqa: E402
from engine.injuries import InjuryTags, play_rate  # noqa: E402
from engine.news_tags import NEWS_RATE  # noqa: E402

TIERS = ("under 15", "15+")
STATUSES = ("OUT", "DOUBTFUL", "QUESTIONABLE", "PROBABLE", "AVAILABLE")


def show(r: fit.Rate) -> str:
    return f"{r.p:6.1%} [{r.lo:.1%}, {r.hi:.1%}]  n {r.n}, {r.players} players" if r.n else "-"


def diff(r: fit.Rate) -> str:
    return f"{r.p:+.4f} [{r.lo:+.4f}, {r.hi:+.4f}]  n {r.n}, {r.players} players" if r.n else "-"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--until", default=day_before(min(RESERVED_WEEKS)), help="last day read")
    ap.add_argument("--split", default="2026-11-30", help="first day of the later part")
    a = ap.parse_args()
    if a.until >= min(RESERVED_WEEKS):
        print(f"Not read: the weeks of {', '.join(RESERVED_WEEKS)} are kept for the next holdout.")
        return 1
    with store.opened() as con:
        hist = History.load(con, store.load_scoring(con))
        tags = InjuryTags.load(con)
    season = max(hist.seasons)
    table = StreakTable.fit(hist, tuple(s for s in hist.seasons if s < season), curve=True)
    for first in (False, True):
        obs = fit.observe(hist, tags, season, a.until, first_tip=first)
        early, late = [o for o in obs if o.date < a.split], [o for o in obs if o.date >= a.split]
        print(f"\n45 min before {'the first tip of the day' if first else 'his own tip'}, through {a.until}: "
              f"{len(obs)} player-games")
        for st in STATUSES:
            for t in (1, 0):
                r = fit.rate(o for o in obs if o.status == st and o.tier == t)
                print(f"  {st:<13}{TIERS[t]:<9} {show(r):<52} before {NEWS_RATE[st]:.2f}"
                      + ("" if r.n >= MIN_CELL else "  (kept: under 60)"))
        for t in (1, 0):
            for lo, hi in ((0, 0), (1, 2), (3, 99)):
                r = fit.rate(o for o in obs if o.status == "UNLISTED" and o.tier == t and lo <= o.streak <= hi)
                print(f"  not listed   {TIERS[t]:<9} {show(r):<52} in use {play_rate('UNLISTED', t, lo):.2f}, "
                      f"{('played the last game', 'missed 1-2', 'missed 3 or more')[(lo > 0) + (lo > 2)]}")

        def fitted(part, by_tier):
            out = {}
            for st in STATUSES:
                for t in (0, 1):
                    r = fit.rate(o for o in part if o.status == st and (o.tier == t or not by_tier))
                    out[st, t] = r.p if r.n >= MIN_CELL else NEWS_RATE[st]
            return out
        flat, tiers = fitted(early, False), fitted(early, True)
        print(f"  Scored from {a.split} on, rates fitted before it (Brier, 90% interval, players resampled):")
        for st in STATUSES:
            sel = [o for o in late if o.status == st]
            if sel:
                print(f"    {st:<13} one rate - old {diff(fit.brier_diff(sel, lambda o: flat[st, o.tier], lambda o: NEWS_RATE[st]))}")
                print(f"    {'':<13} by tier - one {diff(fit.brier_diff(sel, lambda o: tiers[st, o.tier], lambda o: flat[st, o.tier]))}")
        quiet = {(t, m): fit.rate(o for o in early if o.status == "UNLISTED" and o.tier == t and (o.streak > 0) == m).p
                 for t in (0, 1) for m in (False, True)}
        sel = [o for o in late if o.status == "UNLISTED"]
        print("    not listed    measured - streak table "
              + diff(fit.brier_diff(sel, lambda o: quiet[o.tier, o.streak > 0],
                                    lambda o: table.rate(o.streak, 30.0 if o.tier else 5.0))))

    print("\nESPN's own tag at the recorded pre-locks")
    obs = fit.observe(hist, fit.EspnTags(hist, season), season, a.until)
    for st in ("OUT", "DAY_TO_DAY", "ACTIVE"):
        for t in (1, 0):
            r = fit.rate(o for o in obs if o.status == st and o.tier == t)
            print(f"  {st:<13}{TIERS[t]:<9} {show(r):<52} before "
                  + (f"{STATUS_PRIOR[st]:.2f}" if st != "ACTIVE" else "the streak table")
                  + ("" if r.n >= MIN_CELL else "  (kept: under 60)"))

    ahead = fit.outs_ahead(hist, tags, season, a.until)
    print(f"\nPlayers OUT for a game, and their team's next 15: {len(ahead)} pairs. Curve = {table.seasons} box scores")
    print("  chance to play the j-th game after it, measured this season / the curve")
    for t in (1, 0):
        for lo, hi in ((1, 1), (2, 2), (3, 5), (6, 10), (11, 20), (21, 99)):
            cells = []
            for j in (1, 2, 3, 5, 8, 12):
                sel = [o for o in ahead if o.tier == t and lo <= o.missed <= hi and o.ahead == j]
                cells.append(f"{fit.rate(sel).p:4.0%}/{sum(fit.curve_p(table, o) for o in sel) / len(sel):4.0%} ({len(sel)})"
                             if sel else "-")
            print(f"  {TIERS[t]:<9} {lo}-{hi} missed: " + "  ".join(cells))

    def old(o):
        return 0.0 if o.days < DEFAULT_OUT_DAYS else table.rate(0, 30.0 if o.tier else 5.0)

    def streak(o):
        return table.rate(o.missed, 30.0 if o.tier else 5.0)
    for name, part in (("all", ahead), (f"from {a.split}", [o for o in ahead if o.seen >= a.split]),
                       ("15+", [o for o in ahead if o.tier]), ("under 15", [o for o in ahead if not o.tier])):
        print(f"  {name:<16} curve - '0 for 7 days, then healthy' "
              f"{diff(fit.brier_diff(part, lambda o: fit.curve_p(table, o), old))}")
        print(f"  {'':<16} curve - 'the next-game rate for every day' "
              f"{diff(fit.brier_diff(part, lambda o: fit.curve_p(table, o), streak))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
