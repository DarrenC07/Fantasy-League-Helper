"""Trade replay: the trade engine's suggestions on past weeks, scored for both teams on what actually happened.

  python scripts/trade_replay.py                       # validation weeks, every team
  python scripts/trade_replay.py --live                # first read the league's shape from ESPN (final day, slots)
  python scripts/trade_replay.py --holdout --phase F   # the locked holdout weeks: ONCE per phase

Read-only toward ESPN. Results go to the store (table trade_replays). Weeks and policies run in parallel processes.
"""
import argparse
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import backtest as bt  # noqa: E402
from engine import store  # noqa: E402
from engine import trade_replay as tr  # noqa: E402
from engine.history import History, day_before  # noqa: E402

WORKERS = 14
_season: dict = {}          # one store read per process


def _one(job):
    """One policy on one week in a worker process ("values": that week's value check; "deals": the league's own trades)."""
    season, week, limit, policy, top = job
    if season not in _season:
        with store.opened() as con:
            _season[season] = tr.Season(con, History.load(con, store.load_scoring(con)), season)
    s = _season[season]
    if policy == "deals":
        return tr.actual_trades(s, before=limit, limit_day=limit)
    return tr.value_rows(s, week, limit) if policy == "values" else tr.replay_week(s, week, limit, [policy], top)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--policies", default=",".join(tr.POLICIES))
    ap.add_argument("--base", default="engine")
    ap.add_argument("--top", type=int, default=5, help="suggestions followed per team and week")
    ap.add_argument("--holdout", action="store_true")
    ap.add_argument("--phase", default="")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--live", action="store_true", help="read ESPN: scoring, slots and the league's shape")
    ap.add_argument("--holdout-from", default="", help="Monday the holdout starts (default: the last 2 complete weeks); "
                    "validation stops before it, outcomes too")
    ap.add_argument("--note", default="")
    ap.add_argument("--no-save", action="store_true")
    a = ap.parse_args()
    now, t0 = datetime.now(), time.time()
    with store.opened() as con:
        if a.live:
            from core.config import load_config
            from core.espn_client import get_league_retry
            from core.league_settings import current
            get_league_retry(load_config(), attempts=3, wait_s=20)
            store.save_scoring(con, current().scoring, now, current().starter_slots, store.league_shape(current()))
        scoring, shape = store.load_scoring(con), store.load_shape(con)
        if not scoring or not shape.get("final_period"):
            print("The store has no league scoring or final day yet: run once with --live.")
            return 1
        hist = History.load(con, scoring)
        season = max(hist.seasons)
        split = bt.split_weeks(hist, season, (season,))
        val, hold = [w for _, w in split["validation"]], [w for _, w in split["holdout"]]
        if a.holdout_from:
            val = [w for w in val + hold if w < a.holdout_from]
            hold = [w for w in bt.complete_weeks(hist, season) if w >= a.holdout_from][:2]
        last_final = max(g.date for gs in hist.by_player.values() for g in gs if g.season == season)
        if a.holdout:
            if not a.phase:
                print("--holdout needs --phase.")
                return 1
            stale = bt.stale_weeks(hist, season, now.date().isoformat())
            if stale:
                print(f"Not opened: week(s) {', '.join(stale)} are over but not final in the store "
                      "(python scripts/record.py --now post_final).")
                return 1
            if len(hold) < 2:
                print(f"Not opened: the holdout needs 2 complete weeks, found {', '.join(hold) or 'none'}.")
                return 1
            bt.open_holdout(con, f"{a.phase}-trades", now, force=a.force)
            part, weeks, limit = "holdout", hold, last_final
        else:
            first = a.holdout_from or (hold[0] if hold else None)
            part, weeks, limit = "validation", val, day_before(first) if first else last_final
    if not weeks:
        print("No weeks to replay.")
        return 1
    print(f"{part}: {len(weeks)} weeks ({weeks[0]} .. {weeks[-1]}), outcomes through {limit}, each trade followed at most "
          f"{tr.WINDOW} days")
    pols = [p for p in a.policies.split(",") if p]
    jobs = [(season, w, limit, p, a.top) for p in [*pols, "values"] for w in weeks] + \
        ([] if a.holdout else [(season, "", limit, "deals", 0)])
    with ProcessPoolExecutor(min(WORKERS, len(jobs))) as ex:
        done = list(zip(jobs, ex.map(_one, jobs)))
    rows = [r for j, rs in done if j[3] in pols for r in rs]
    m = tr.metrics(rows, base=a.base if a.base in pols else None)
    c = lambda o: f"{o['v']:+.1f} [{o['lo']:+.1f}, {o['hi']:+.1f}]"      # noqa: E731
    print(f"\n{m['n_team_weeks']} team-weeks, FP per 7 days (90% interval)")
    for n, x in m["policies"].items():
        print(f"  {n:<11} {x['n_trades']:>3} trades  per team-week {c(x['real_me'])}"
              + (f"  | per trade: us {c(x['per_trade_me'])} (predicted {x['pred_me']:+.1f}), them {c(x['per_trade_them'])} "
                 f"(predicted {x['pred_them']:+.1f}), imbalance {c(x['imbalance'])}" if x["n_trades"] else "")
              + (f"  | vs {a.base} {c(x['vs_base'])}" if "vs_base" in x else ""))
    top = [r for r in rows if r.policy == pols[0] and r.partner is not None]
    for days in sorted({r.days for r in top}, reverse=True):
        sel = [r for r in top if r.days == days]
        rate = lambda k: sum(getattr(r, k) for r in sel) * 7 / days / len(sel)      # noqa: B023, E731
        print(f"    {pols[0]}, followed {days:>2} days: {len(sel):>3} trades, us {rate('real_me'):+.1f} "
              f"(predicted {rate('pred_me'):+.1f}), them {rate('real_them'):+.1f}")
    print("    shapes " + ", ".join(f"{k} x{v}" for k, v in Counter(f"{len(r.give)}-for-{len(r.get)}" for r in top).most_common()))
    v = tr.value_summary([r for j, rs in done if j[3] == "values" for r in rs])
    if v.get("n"):
        print(f"\nSeason-long values, {v['n']} player-weeks: error per team game {v['mae']['projection']:.2f} projection vs "
              f"{v['mae']['averages']:.2f} averages (difference {c(v['diff'])}); pairs ordered right "
              f"{v['pairs']['projection']:.1f}% vs {v['pairs']['averages']:.1f}%")
    deals = [d for j, rs in done if j[3] == "deals" for d in rs]
    if deals:
        print(f"\nThe league's own trades before {limit}: {len(deals)}")
    for d in deals:
        print(f"  {d['day']}: teams {d['a']} and {d['b']}, {len(d['give'])}-for-{len(d['get'])}, VOR gap {d['gap']:+.0f} "
              f"(form {d['form_gap']:+.0f}) {'fair' if d['fair'] else 'NOT fair'}; index {d['index'][d['a']]:+.2f} / "
              f"{d['index'][d['b']]:+.2f}; lineup gain {d['gain'][d['a']]:+.0f} / {d['gain'][d['b']]:+.0f}; got per 7 days "
              f"{d['got_fp7'][d['a']]:.0f} / {d['got_fp7'][d['b']]:.0f} over {d['days']} days")
    if not a.no_save:
        with store.opened() as con:
            tr.save(con, m, f"{part} top {a.top}", part, season, weeks, now, a.note)
    print(f"\n{time.time() - t0:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
