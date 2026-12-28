"""Add/drop replay: past weeks re-decided by the move engine, vs the managers' actual moves (and the old scout's).

  python scripts/move_replay.py                        # validation weeks, all teams, the default policies
  python scripts/move_replay.py --live                 # also find our team (ESPN login): "ours" scope + old scout
  python scripts/move_replay.py --policies moves,moves_bar10 --note "hypothesis: ..."
  python scripts/move_replay.py --holdout --phase E    # the locked holdout weeks: ONCE per phase

Read-only toward ESPN (--live reads the league to find our team and the league's shape). Results go to the store
(table move_replays) and the scoreboard page (docs/private/scoreboard.html).
"""
import argparse
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine import backtest as bt  # noqa: E402
from engine import move_replay as mr  # noqa: E402
from engine import scoreboard, store  # noqa: E402
from engine.availability import StreakTable  # noqa: E402
from engine.history import History, day_before  # noqa: E402
from scripts.backtest import PAGE  # noqa: E402

REPORTS = Path(__file__).resolve().parent.parent / "reports"
ACTIVE_ADDS = 4         # "active" scope: teams with this many actual adds in the replayed span


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--policies", default="moves,moves_news,moves_official,moves_curve,moves_official_curve,moves_min_news,moves_bar0,moves_bar10,moves_bar30,moves_symdrop,moves_w15,moves_w40")
    ap.add_argument("--base", default="moves")
    ap.add_argument("--holdout", action="store_true")
    ap.add_argument("--phase", default="")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--live", action="store_true", help="read ESPN: our team id and the league shape")
    ap.add_argument("--holdout-from", default="", help="Monday the holdout starts (default: the last 2 complete weeks); "
                    "validation stops before it, outcomes too")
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
        shape = store.load_shape(con)
        if not shape:
            print("No league shape in the store yet (playoff teams, IR slots): run once with --live.")
            return 1
        t0 = time.time()
        hist = History.load(con, scoring)
        season = max(hist.seasons)
        split = bt.split_weeks(hist, season, (season,))
        hold_weeks = [w for _, w in split["holdout"]]
        if a.holdout_from:
            done = bt.complete_weeks(hist, season)
            split = {"validation": [(s, w) for s, w in split["validation"] + split["holdout"] if w < a.holdout_from],
                     "holdout": [(season, w) for w in done if w >= a.holdout_from][:2]}
            hold_weeks = [w for _, w in split["holdout"]] or [a.holdout_from]
        last_final = max(g.date for gs in hist.by_player.values() for g in gs if g.season == season)
        if a.holdout:
            if not a.phase:
                print("--holdout needs --phase.")
                return 1
            stale = bt.stale_weeks(hist, season, now.date().isoformat())
            if stale:
                print(f"Not opened: week(s) {', '.join(stale)} not final in the store yet "
                      "(python scripts/record.py --now post_final).")
                return 1
            bt.open_holdout(con, f"{a.phase}-moves", now, force=a.force)
            part, weeks, limit = "holdout", hold_weeks, last_final
        else:
            part = "validation"
            weeks = [w for s, w in split["validation"] if s == season]
            limit = day_before(hold_weeks[0]) if hold_weeks else last_final     # never read holdout outcomes
        pols = [mr.POLICIES[n] for n in a.policies.split(",") if n]
        scripted = {}
        if ours is not None:
            period_day = {p: d for p, d in con.execute("SELECT period, date FROM periods WHERE season = ?", (season,))}
            picks = {d: mv for d, mv in mr.old_scout_picks(REPORTS, period_day).items() if d <= limit}
            if picks:
                scripted["old_scout"] = {ours: picks}
        table = StreakTable.fit(hist, tuple(s for s in hist.seasons if s < season), curve=True)
        print(f"{part}: {len(weeks)} weeks ({weeks[0] if weeks else '-'} .. {weeks[-1] if weeks else '-'}), outcomes "
              f"through {limit}; policies {', '.join(p.name for p in pols)}"
              + (f"; old scout picks on {len(scripted['old_scout'][ours])} days" if scripted else ""))
        tws = mr.replay(con, hist, season, weeks, pols, limit_day=limit, table=table, shape=shape, scripted=scripted,
                        log=print)
        print(f"replayed {len(tws)} team-weeks in {time.time() - t0:.0f} s")
        names = [p.name for p in pols]
        active = {t for t in {x.team_id for x in tws} if sum(x.actual_adds for x in tws if x.team_id == t) >= ACTIVE_ADDS}
        scopes = [("all", tws, names), ("active", [x for x in tws if x.team_id in active], names)]
        if ours is not None:
            scopes.append(("ours", [x for x in tws if x.team_id == ours], names + list(scripted)))
        for scope, sel, pn in scopes:
            m = mr.metrics(sel, pn, base=a.base if a.base in pn else None)
            if not m.get("n_team_weeks"):
                continue
            print(f"\n{scope}: {m['n_team_weeks']} team-weeks (ROS window {m['ros_days']} days)")
            for n in ["actual"] + pn:
                x = m["policies"][n]
                c = lambda o: f"{o['v']:+.1f} [{o['lo']:+.1f}, {o['hi']:+.1f}]"
                print(f"  {n:<14} week {c(x['week'])}  ros {c(x['ros'])}  total {c(x['total'])}  adds {x['adds']:.2f}"
                      + (f"  per add {x['per_add']:.1f}" if x["per_add"] is not None else "")
                      + (f"  vs actual {c(x['vs_actual'])}" if "vs_actual" in x else "")
                      + (f"  vs {a.base} {c(x['vs_base']['total'])}" if "vs_base" in x and n != a.base else ""))
            if not a.no_save:
                mr.save(con, sel, m, pols, f"{part} {scope}", part, season, weeks, scope, now, a.note)
        if not a.no_save:
            opened = {k[len("holdout:"):]: v for k, v in
                      con.execute("SELECT key, value FROM meta WHERE key LIKE 'holdout:%'").fetchall()}
            Path(PAGE).write_text(scoreboard.render(scoreboard.collect(con, split, opened, now)), encoding="utf-8")
            print(f"\nScoreboard: {PAGE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
