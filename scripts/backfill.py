"""Backfill the engine's store (cache/engine.db) with everything ESPN still serves. Read-only toward ESPN.

  python scripts/backfill.py                 # all steps (a few minutes; safe to repeat: every write is an upsert)
  python scripts/backfill.py --only feed lineups
  python scripts/backfill.py --official      # this season's official injury reports (the NBA's site, no ESPN login):
                                             #   one PDF per tip time, ~100 KB each, one at a time; missing ones only
  python scripts/backfill.py --counts        # row counts per table, nothing fetched

Steps: schedule (pro schedule -> periods, future games), games (every player's per-game lines this season and
last, season totals last season), older (per-game lines and totals two and three seasons back, public endpoint), scoreboard (NBA results
this season and last), lineups (every team's slots for every past scoring period), feed (the whole activity
feed), matchups (scores per scoring period), snapshot (today's injury tags / return dates / % rostered / ESPN
projections / standings, kind "backfill"), news (ESPN news + props for rostered and 2%+ rostered players,
RotoWire / NBC from cache/web_news.json, the old status log, cross-source de-duplication).
"""
import argparse
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import load_config  # noqa: E402
from core.espn_client import get_league_retry  # noqa: E402
from engine import backfill as bf  # noqa: E402
from engine import official, recorder, store  # noqa: E402

SEASONS_BACK = 3      # last season (league endpoint) + two older ones (public endpoint)


def OLDER(league) -> list[int]:   # noqa: N802
    return [league.year - k for k in range(2, SEASONS_BACK + 1)]


STEPS = ("schedule", "games", "older", "scoreboard", "lineups", "feed", "matchups", "snapshot", "news")


def scoreboard_days(con, league, today: date) -> list[date]:
    """Every stored season, Oct 1 - Jun 30, through today. Past days already stored with final results are skipped,
    so a repeat only fetches what's missing."""
    r = con.execute("SELECT MIN(date) FROM periods WHERE season = ?", (league.year,)).fetchone()
    start = date.fromisoformat(r[0]) if r and r[0] else date(league.year - 1, 10, 1)
    days = [d for k in range(SEASONS_BACK, 0, -1)
            for d in bf.season_days(date(league.year - k - 1, 10, 1), date(league.year - k, 6, 30))]
    days += bf.season_days(min(start, date(league.year - 1, 10, 15)), today)
    have = {x[0] for x in con.execute("SELECT DISTINCT date FROM nba_games WHERE status = 'STATUS_FINAL'")}
    recent = (today - timedelta(days=1)).isoformat()
    return [d for d in days if d.isoformat() not in have or d.isoformat() >= recent]


def backfill_official(con, now: datetime) -> int:
    first = con.execute("SELECT MIN(date) FROM periods WHERE season = (SELECT MAX(season) FROM periods)").fetchone()[0]
    run = store.start_run(con, "backfill:official", now)
    todo = official.due(con, now, first)
    out = official.sync(con, todo, now)
    store.finish_run(con, run, not out["failed"], repr(out))
    print(f"{len(todo)} report times since {first}: {out}")
    print("Players matched to nobody in the store (name, team, reports):")
    for name, team, n in con.execute("SELECT player_name, team_id, COUNT(*) FROM official_status WHERE player_id IS NULL "
                                     "AND player_name <> '' GROUP BY 1, 2 ORDER BY 3 DESC"):
        print(f"  {name} ({team}): {n}")
    return 1 if out["failed"] else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="+", choices=STEPS)
    ap.add_argument("--official", action="store_true")
    ap.add_argument("--counts", action="store_true")
    a = ap.parse_args()
    con = store.connect()
    if a.counts:
        for t, n in store.counts(con).items():
            print(f"{t:<20} {n:>8}")
        return 0
    if a.official:
        return backfill_official(con, datetime.now())
    steps = a.only or STEPS
    cfg = load_config()
    league = get_league_retry(cfg, attempts=3, wait_s=20)
    now = datetime.now()
    run = store.start_run(con, "backfill:" + ",".join(steps), now)
    done = {}

    def step(name, fn):
        if name not in steps:
            return None
        t0 = time.monotonic()
        res = fn()
        done[name] = res
        print(f"{name:<11} {res}  ({time.monotonic() - t0:.0f}s)", flush=True)
        return res

    try:
        step("schedule", lambda: bf.sync_schedule(con, league))
        pool_box: dict = {}

        def games():
            n_p, n_g, n_t, pool, _ = bf.sync_players_and_games(con, league, now, 200, (league.year, league.year - 1))
            pool_box["pool"] = pool
            return {"players": n_p, "games": n_g, "totals": n_t}
        step("games", games)

        def ids():
            return [r[0] for r in con.execute("SELECT player_id FROM players")]
        step("older", lambda: bf.sync_older_seasons(con, ids(), OLDER(league), now))
        step("scoreboard", lambda: bf.sync_scoreboard(con, scoreboard_days(con, league, now.date())))
        if {"scoreboard", "games", "older"} & set(steps):
            for season in [league.year - 1] + OLDER(league):
                bf.derive_past_periods(con, season)
        step("lineups", lambda: bf.sync_lineups(con, league, list(range(1, league.scoringPeriodId + 1))))
        step("feed", lambda: bf.sync_feed(con, league, all_pages=True))
        step("matchups", lambda: bf.sync_matchups(con, league))

        def snapshot():
            pool = pool_box.get("pool") or bf.fetch_pool(league)
            pool_box["pool"] = pool
            snap = recorder._new_snapshot(con, "backfill", league.year, league.scoringPeriodId, now,
                                          note="first full snapshot")
            if snap is None:
                return "already taken for this period"
            injured = [int(e["id"]) for e in pool if (e["player"].get("injuryStatus") or "ACTIVE") != "ACTIVE"]
            cards = {int(c["id"]): c for c in bf.fetch_cards(league, injured, 1, (league.year,))}
            return {"status": recorder.record_status(con, league, snap, now, pool, cards),
                    "standings": bf.sync_standings(con, league, snap)}
        step("snapshot", snapshot)

        def news():
            pool = pool_box.get("pool") or bf.fetch_pool(league)
            out = {"status_log": bf.import_status_log(con)}
            out["espn"], out["props"] = bf.sync_espn_news(con, league, recorder.news_targets(con, pool, limit=600), now)
            out["web"] = bf.import_web_news(con, now)
            out["dups"] = bf.dedupe_news(con)
            return out
        step("news", news)
        store.set_meta(con, "last_backfill", store.iso(now))
        store.finish_run(con, run, True, repr(done))
    except Exception as e:
        store.finish_run(con, run, False, f"{type(e).__name__}: {e}")
        raise
    print()
    for t, n in store.counts(con).items():
        print(f"{t:<20} {n:>8}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
