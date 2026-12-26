"""Fit the minutes model (engine/minutes.py) on past seasons and print its weights. Offline, writes nothing.

  python scripts/fit_minutes.py                    # every season before the current one
  python scripts/fit_minutes.py --seasons 2024,2025 --horizon week

A new fit goes into engine/minutes.COEF only after it wins on data it wasn't fitted on (scripts/backtest.py).
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import minutes, store  # noqa: E402
from engine.backtest import HORIZONS  # noqa: E402
from engine.history import History  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seasons", default="")
    ap.add_argument("--horizon", default="next_day", choices=HORIZONS)
    a = ap.parse_args()
    with store.opened() as con:
        hist = History.load(con, store.load_scoring(con))
    seasons = tuple(int(s) for s in a.seasons.split(",") if s) or tuple(hist.seasons[:-1])
    print(f"{a.horizon}, fitted on {', '.join(map(str, seasons))}: {minutes.fit(hist, seasons, a.horizon)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
