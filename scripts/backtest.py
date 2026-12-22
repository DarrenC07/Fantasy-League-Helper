"""Walk-forward backtest of the engine's models on the local store (cache/engine.db), plus the scoreboard page.

  python scripts/backtest.py                          # every model, validation weeks, both horizons; store + page
  python scripts/backtest.py --seasons 2027,2026      # also score a full earlier season (rolling origin, its weeks)
  python scripts/backtest.py --models season_avg --note "hypothesis: ..."
  python scripts/backtest.py --holdout --phase C      # the locked final holdout: ONCE per phase
  python scripts/backtest.py --page-only              # rebuild the page from stored results
  python scripts/backtest.py --live                   # re-read the league's scoring from ESPN first

Scoring comes from ESPN (cached in the store by every recorder snapshot; --live refreshes it). Offline otherwise.
Writes cache/engine.db (table backtests) and docs/private/scoreboard.html (private).
"""
import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import ROOT  # noqa: E402
from engine import backtest as bt  # noqa: E402
from engine import scoreboard, store  # noqa: E402
from engine.history import History  # noqa: E402

PAGE = ROOT / "docs" / "private" / "scoreboard.html"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default=",".join(bt.MODELS))
    ap.add_argument("--baseline", default="season_avg")
    ap.add_argument("--seasons", default="", help="seasons to score (default: the current one)")
    ap.add_argument("--horizons", default=",".join(bt.HORIZONS))
    ap.add_argument("--holdout", action="store_true")
    ap.add_argument("--phase", default="")
    ap.add_argument("--force", action="store_true", help="re-open the holdout (logged; avoid)")
    ap.add_argument("--label", default="")
    ap.add_argument("--note", default="")
    ap.add_argument("--page-only", action="store_true")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--out", default=str(PAGE))
    a = ap.parse_args()
    now = datetime.now()

    with store.opened() as con:
        bt.ensure_schema(con)
        if a.live:
            from core.config import load_config
            from core.espn_client import get_league_retry
            from core.league_settings import current
            get_league_retry(load_config(), attempts=3, wait_s=20)
            store.save_scoring(con, current().scoring, now, current().starter_slots, store.league_shape(current()))
        scoring = store.load_scoring(con)
        if not scoring:
            print("No league scoring in the store yet: run with --live (or let the recorder take a snapshot).")
            return 1
        hist = History.load(con, scoring)
        current_season = max(hist.seasons)
        seasons = tuple(int(s) for s in a.seasons.split(",") if s) or (current_season,)
        split = bt.split_weeks(hist, current_season, seasons)
        opened = {k[len("holdout:"):]: v for k, v in
                  con.execute("SELECT key, value FROM meta WHERE key LIKE 'holdout:%'").fetchall()}

        if not a.page_only:
            part = "holdout" if a.holdout else "validation"
            if a.holdout:
                if not a.phase:
                    print("--holdout needs --phase (the holdout opens once per phase).")
                    return 1
                stale = bt.stale_weeks(hist, current_season, now.date().isoformat())
                if stale:
                    print(f"Not opened: week(s) {', '.join(stale)} are over but not final in the store "
                          "(python scripts/record.py --now post_final).")
                    return 1
                bt.open_holdout(con, a.phase, now, force=a.force)
                opened[a.phase] = store.iso(now)
            weeks = split[part]
            names = [n for n in a.models.split(",") if n]
            unknown = [n for n in names if n not in bt.MODELS]
            if unknown:
                print(f"Unknown model(s): {', '.join(unknown)}. Known: {', '.join(bt.MODELS)}")
                return 1
            if a.baseline not in names:
                names.insert(0, a.baseline)
            print(f"{part}: {len(weeks)} weeks of {'+'.join(map(str, seasons)) if not a.holdout else current_season}"
                  f", models {', '.join(names)}")
            for hz in a.horizons.split(","):
                # A holdout run is walked in after the current season's earlier weeks (predicted, not scored).
                warm = [w for w in split["validation"] if w[0] == current_season] if a.holdout else []
                r = bt.run(hist, [bt.MODELS[n]() for n in names], weeks, hz, part, warmup=warm)
                m = bt.metrics(r, baseline=a.baseline)
                bt.save(con, r, m, a.label or f"{part} {hz}", now, a.note)
                print(f"\n{hz}: {m['n_games']} games, {m['n_players']} players, "
                      f"{m.get('n_player_weeks', 0)} player-weeks")
                for n in names:
                    x = m["models"][n]
                    rk = m.get("ranking", {}).get("ranking_pool", {}).get(n)
                    d = x["mae"]["diff"]
                    print(f"  {n:<14} MAE {x['mae']['v']:.3f} (d {d['v']:+.3f} [{d['lo']:+.3f}, {d['hi']:+.3f}])  "
                          f"weekly {x.get('weekly_err', {}).get('v', float('nan')):.1f}%  bias {x['bias']['v']:+.2f}  "
                          f"rank pool {rk['v'] if rk else float('nan'):.1f}%  "
                          f"cover80 {x.get('coverage80', {}).get('v', float('nan')):.1f}%")

        Path(a.out).write_text(scoreboard.render(scoreboard.collect(con, {k: v for k, v in split.items()}, opened, now)),
                               encoding="utf-8")
        print(f"\nScoreboard: {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
