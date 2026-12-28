"""Lineup replay: past fantasy days re-decided by the engine, vs the managers' actual lineups and the hindsight best.

  python scripts/replay.py                      # validation weeks, all teams, every policy; store + scoreboard page
  python scripts/replay.py --live               # also find our team (ESPN login) and score it on its own
  python scripts/replay.py --policies engine,engine_floor --note "hypothesis: ..."
  python scripts/replay.py --holdout --phase D  # the locked holdout weeks: ONCE per phase
  python scripts/replay.py --fresh              # the current week's finished days (in no split yet)

Read-only toward ESPN (--live reads the league to find our team and the starting slots). Results go to the store
(table lineup_replays) and the scoreboard page (docs/private/scoreboard.html).
"""
import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import backtest as bt  # noqa: E402
from engine import replay as rp  # noqa: E402
from engine import scoreboard, store  # noqa: E402
from engine.availability import StreakTable  # noqa: E402
from engine.history import History, week_of  # noqa: E402
from scripts.backtest import PAGE  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--policies", default=",".join(n for n in rp.POLICIES if n != "oracle_p"),
                    help="oracle_p is a diagnostic (sees who played); add it by name")
    ap.add_argument("--base", default="engine", help="policy every other one is compared with (paired)")
    ap.add_argument("--holdout", action="store_true")
    ap.add_argument("--fresh", action="store_true", help="the current (incomplete) week's finished days")
    ap.add_argument("--phase", default="")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--live", action="store_true", help="read ESPN: our team id and the starting slots")
    ap.add_argument("--note", default="")
    ap.add_argument("--no-save", action="store_true")
    a = ap.parse_args()
    now = datetime.now()
    ours = None
    with store.opened() as con:
        if a.live:
            from core.config import load_config
            from core.espn_client import find_team, get_league_retry
            from core.league_settings import current
            cfg = load_config()
            league = get_league_retry(cfg, attempts=3, wait_s=20)
            ours = find_team(league.teams, cfg.swid, cfg.team_id).team_id      # used in memory only, never stored
            store.save_scoring(con, current().scoring, now, current().starter_slots, store.league_shape(current()))
        scoring = store.load_scoring(con)
        if not scoring:
            print("No league scoring in the store yet: run with --live.")
            return 1
        t0 = time.time()
        hist = History.load(con, scoring)
        season = max(hist.seasons)
        split = bt.split_weeks(hist, season, (season,))
        if a.holdout:
            if not a.phase:
                print("--holdout needs --phase.")
                return 1
            stale = bt.stale_weeks(hist, season, now.date().isoformat())
            if stale:
                print(f"Not opened: week(s) {', '.join(stale)} not final in the store yet "
                      "(python scripts/record.py --now post_final).")
                return 1
            bt.open_holdout(con, f"{a.phase}-lineup", now, force=a.force)
            part, weeks = "holdout", [w for _, w in split["holdout"]]
        elif a.fresh:
            done = set(bt.complete_weeks(hist, season))
            last_final = max(g.date for gs in hist.by_player.values() for g in gs if g.season == season)
            part, weeks = "fresh", sorted({week_of(last_final)} - done)
            if set(weeks) & set(bt.RESERVED_WEEKS):
                print(f"Not opened: {weeks[0]} is kept for the next holdout.")
                return 1
        else:
            part, weeks = "validation", [w for s, w in split["validation"] if s == season]
        pols = [rp.POLICIES[n] for n in a.policies.split(",") if n]
        table = StreakTable.fit(hist, tuple(s for s in hist.seasons if s < season))
        print(f"{part}: {len(weeks)} weeks ({weeks[0] if weeks else '-'} .. {weeks[-1] if weeks else '-'}), "
              f"policies {', '.join(p.name for p in pols)}, slots {', '.join(rp.starter_slots(con))}")
        days = rp.replay(con, hist, season, weeks, pols, table=table, log=print)
        if a.fresh:
            days = [d for d in days if d.day <= last_final]
        print(f"replayed {len(days)} team-days in {time.time() - t0:.0f} s")
        names = [p.name for p in pols]
        scopes = [("all", days)] + ([("ours", [d for d in days if d.team_id == ours])] if ours else [])
        for scope, ds in scopes:
            m = rp.metrics(ds, names, base=a.base if a.base in names else None)
            if not m["n_team_days"]:
                continue
            print(f"\n{scope}: {m['n_team_days']} team-days ({m['n_contested']} contested), "
                  f"ESPN team points matched on {m['recorded_match']:.1f}%; actual {m['actual_fp']:.1f}, "
                  f"hindsight best {m['best_fp']:.1f} FP/day")
            for n in ["actual"] + names:
                x = m["policies"][n]
                va = x.get("vs_actual")
                print(f"  {n:<13} {x['fp']['v']:6.1f} FP/day  "
                      + (f"vs actual {va['v']:+.2f} [{va['lo']:+.2f}, {va['hi']:+.2f}]  "
                         f"gap closed {x['gap_closed']['v']:+.0f}%  W/L {x['wins']}/{x['losses']}  " if va else "")
                      + f"right {x['right_pct']['v']:.1f}% [{x['right_pct']['lo']:.1f}, {x['right_pct']['hi']:.1f}]"
                      + (f"  vs {a.base} {x['vs_base']['fp']['v']:+.2f} [{x['vs_base']['fp']['lo']:+.2f}, "
                         f"{x['vs_base']['fp']['hi']:+.2f}]" if "vs_base" in x and n != a.base else ""))
            if not a.no_save:
                rp.save(con, ds, m, pols, f"{part} {scope}", part, season, weeks, scope, now, a.note)
        if not a.no_save:
            opened = {k[len("holdout:"):]: v for k, v in
                      con.execute("SELECT key, value FROM meta WHERE key LIKE 'holdout:%'").fetchall()}
            full = bt.split_weeks(hist, season, (season,))
            Path(PAGE).write_text(scoreboard.render(scoreboard.collect(con, full, opened, now)), encoding="utf-8")
            print(f"\nScoreboard: {PAGE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
