"""The recorder: snapshots of what ESPN won't serve later (injury tags, expected return dates, ESPN projections,
% rostered, news, player props), plus the day's box scores, lineups, feed, matchup scores and standings.

Two snapshot kinds per game day, each recorded once (store `snapshots` is unique on (kind, season, period), so a
repeat is a no-op):
- post_final (period P): once P's stats are final (`core.timing.decision_window().stats_final_through >= P`),
  usable for POST_FINAL_FOR after the slate's estimated end (a PC asleep overnight records it in the morning).
- pre_lock (period P): PRE_LOCK_BEFORE before P's first tip, until that tip: the tags and props as they stood
  when lineups had to be set.

Every tick also stores the NBA's official injury reports that came online for the coming re-checks (engine/official.py).

`tick()` is cheap: the plan (due times for the next few periods) is cached in the store's meta table and rebuilt
from the league every PLAN_TTL, so the 5-minute caller (scripts/game_night.py) loads the league only to rebuild
the plan or to record. Read-only toward ESPN. Every agent starts from decision_window(): the recorder uses it to
decide whether a period's stats are final.
"""
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from core.league_settings import current
from core.timing import decision_window, slate
from engine import backfill as bf
from engine import espn_parse as ep
from engine import official, store

POST_FINAL, PRE_LOCK = "post_final", "pre_lock"
PRE_LOCK_BEFORE = timedelta(minutes=75)    # before the day's first tip (re-checks run at 45 min: record first)
POST_FINAL_FOR = timedelta(hours=20)       # a missed post-final snapshot is still worth taking the next day
PLAN_TTL = timedelta(hours=3)
CARD_PERIODS = 4                           # per-game lines refreshed for the last few periods (stat corrections)
NEWS_MAX = 150                             # ESPN news requests per snapshot (players with new news only)
PROPS_MAX = 120                            # prop requests per pre-lock snapshot
OFFICIAL_BACK = timedelta(days=3)          # official injury reports missed while the PC slept are fetched this far back
NEWS_MIN_OWNED = 2.0                       # % rostered: ESPN news for these and every rostered player


@dataclass(frozen=True)
class Due:
    kind: str
    season: int
    period: int
    at: datetime
    until: datetime

    def to_dict(self) -> dict:
        d = asdict(self)
        d["at"], d["until"] = store.iso(self.at), store.iso(self.until)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Due":
        return cls(d["kind"], d["season"], d["period"], datetime.fromisoformat(d["at"]),
                   datetime.fromisoformat(d["until"]))


def plan_from_slates(slates, season: int) -> list[Due]:
    """Pure. slates: core.timing.Slate objects (periods with no games are skipped)."""
    out = []
    for s in slates:
        if not s.tips:
            continue
        out.append(Due(PRE_LOCK, season, s.period, s.first_tip - PRE_LOCK_BEFORE, s.first_tip))
        out.append(Due(POST_FINAL, season, s.period, s.est_final, s.est_final + POST_FINAL_FOR))
    return sorted(out, key=lambda d: d.at)


def plan_for(league) -> list[Due]:
    sp = league.scoringPeriodId
    return plan_from_slates([slate(league, p) for p in range(max(1, sp - 1), sp + 3)], league.year)


def due_now(plan: list[Due], done: set[tuple[str, int, int]], now: datetime) -> list[Due]:
    """Pure. The latest due snapshot of each kind not yet taken (older missed ones are passed over: the next
    post-final refreshes several periods of box scores anyway, and an old pre-lock state can't be re-read)."""
    out = []
    for kind in (POST_FINAL, PRE_LOCK):
        cands = [d for d in plan if d.kind == kind and d.at <= now < d.until
                 and (d.kind, d.season, d.period) not in done]
        if cands:
            out.append(max(cands, key=lambda d: d.at))
    return out


def done_keys(con) -> set[tuple[str, int, int]]:
    return {(r[0], r[1], r[2]) for r in con.execute("SELECT kind, season, period FROM snapshots")}


def cached_plan(con, now: datetime) -> list[Due] | None:
    raw = store.get_meta(con, "recorder_plan")
    if not raw:
        return None
    d = json.loads(raw)
    if now - datetime.fromisoformat(d["built"]) > PLAN_TTL:
        return None
    return [Due.from_dict(x) for x in d["due"]]


def save_plan(con, plan: list[Due], now: datetime) -> None:
    store.set_meta(con, "recorder_plan", json.dumps({"built": store.iso(now), "due": [d.to_dict() for d in plan]}))
    con.commit()


# ---------------- snapshots ----------------

def _new_snapshot(con, kind: str, season: int, period: int, now: datetime, note: str = "") -> int | None:
    cur = con.execute("INSERT OR IGNORE INTO snapshots(kind, season, period, taken_at, note) VALUES(?, ?, ?, ?, ?)",
                      (kind, season, period, store.iso(now), note))
    return cur.lastrowid if cur.rowcount else None


def previous_status(con, season: int, before_snap: int) -> dict[int, tuple[str, str | None]]:
    """Each player's (status, expected return) at the latest earlier snapshot of the season (every snapshot covers
    the whole pool, so one snapshot is enough)."""
    r = con.execute("SELECT MAX(s.snap_id) FROM snapshots s WHERE s.season = ? AND s.snap_id < ? AND EXISTS "
                    "(SELECT 1 FROM player_status p WHERE p.snap_id = s.snap_id)", (season, before_snap)).fetchone()
    if not r or r[0] is None:
        return {}
    return {x[0]: (x[1], x[2]) for x in con.execute(
        "SELECT player_id, injury_status, expected_return FROM player_status WHERE snap_id = ?", (r[0],))}


def record_status(con, league, snap_id: int, now: datetime, pool: list[dict], cards: dict[int, dict]) -> int:
    rows = [ep.status_row(e, snap_id, league.year, cards.get(int(e["id"]))) for e in pool]
    prev = previous_status(con, league.year, snap_id)
    store.insert_ignore(con, "status_events", ep.status_changes(prev, rows, now))
    store.upsert(con, "player_status", rows, ("snap_id", "player_id"))
    con.execute("UPDATE snapshots SET n_players = ? WHERE snap_id = ?", (len(rows), snap_id))
    con.commit()
    return len(rows)


def news_targets(con, pool: list[dict], limit: int = NEWS_MAX) -> list[tuple[int, str]]:
    """Rostered players and anyone NEWS_MIN_OWNED+ % rostered whose ESPN lastNewsDate is newer than the newest
    ESPN item stored for him."""
    newest = {r[0]: r[1] for r in con.execute(
        "SELECT player_id, MAX(published) FROM news WHERE source = 'ESPN' GROUP BY player_id")}
    out = []
    for e in pool:
        p = e.get("player", {})
        pid = int(e["id"])
        if e.get("status") != "ONTEAM" and ((p.get("ownership") or {}).get("percentOwned") or 0) < NEWS_MIN_OWNED:
            continue
        last = ep.ms_to_local(p.get("lastNewsDate"))
        have = newest.get(pid)
        if last is None or (have and datetime.fromisoformat(have) >= last - timedelta(minutes=1)):
            continue
        out.append((pid, p.get("fullName", "")))
    return out[:limit]


def prop_targets(league, pool: list[dict], period: int, limit: int = PROPS_MAX) -> list[tuple[int, str]]:
    """Rostered players whose NBA team plays in `period` (props are posted for that night's games)."""
    playing = {int(tid) for tid, sched in league.pro_schedule.items() if sched.get(str(period))}
    return [(int(e["id"]), e.get("player", {}).get("fullName", "")) for e in pool
            if e.get("status") == "ONTEAM" and e.get("player", {}).get("proTeamId") in playing][:limit]


def record(con, league, due: Due, now: datetime, log=print) -> dict | None:
    """Take one snapshot. Returns a summary, or None when it was already taken / not ready yet."""
    if due.kind == POST_FINAL and decision_window(league, now).stats_final_through < due.period:
        log(f"recorder: period {due.period} stats not final yet")
        return None
    snap = _new_snapshot(con, due.kind, due.season, due.period, now)
    if snap is None:
        return None
    con.commit()
    run = store.start_run(con, f"record:{due.kind}:{due.period}", now)
    out: dict = {"kind": due.kind, "period": due.period}
    store.save_scoring(con, current().scoring, now, current().starter_slots, store.league_shape(current()))       # the rules as ESPN served them today (for replays)
    try:
        pool = bf.fetch_pool(league)
        if due.kind == POST_FINAL:
            out["players"], out["games"], _, pool, cards = bf.sync_players_and_games(
                con, league, now, CARD_PERIODS, (league.year,), pool=pool)
            out["status"] = record_status(con, league, snap, now, pool, cards)
            out["lineups"] = bf.sync_lineups(con, league, sorted({max(1, due.period - 1), due.period}))
            out["feed"] = bf.sync_feed(con, league, all_pages=False, limit=300)
            out["matchups"] = bf.sync_matchups(con, league)[1]
            out["standings"] = bf.sync_standings(con, league, snap)
            out["schedule"] = bf.sync_schedule(con, league)
            day = datetime.fromisoformat(store_period_date(con, league.year, due.period) or now.date().isoformat())
            out["scoreboard"] = bf.sync_scoreboard(con, [day.date() - timedelta(days=1), day.date()], log=log)
            out["news"], out["props"] = bf.sync_espn_news(con, league, news_targets(con, pool), now)
        else:
            ids = [int(e["id"]) for e in pool if (e.get("player", {}).get("injuryStatus") or "ACTIVE") != "ACTIVE"]
            cards = {int(c["id"]): c for c in bf.fetch_cards(league, ids, 1, (league.year,))}
            store.upsert(con, "players", [ep.player_row(e, now) for e in pool], ("player_id",), keep=("first_seen",))
            out["status"] = record_status(con, league, snap, now, pool, cards)
            n1, p1 = bf.sync_espn_news(con, league, news_targets(con, pool), now)
            n2, p2 = bf.sync_espn_news(con, league, prop_targets(league, pool, due.period), now)
            out["news"], out["props"] = n1 + n2, p1 + p2
            day = store_period_date(con, league.year, due.period)
            if day:
                try:        # lines are a bonus: a scoreboard hiccup must not cost the tags already recorded
                    out["odds"] = bf.sync_odds(con, datetime.fromisoformat(day).date(), now)
                except Exception as e:  # noqa: BLE001
                    out["odds"] = f"failed: {type(e).__name__}"
        out["web_news"] = bf.import_web_news(con, now)
        out["dups"] = bf.dedupe_news(con, now - timedelta(days=3))
        store.finish_run(con, run, True, json.dumps(out))
        return out
    except Exception as e:
        # Keep the snapshot only if its status rows landed; otherwise free the key so the next tick retries.
        got = con.execute("SELECT COUNT(*) FROM player_status WHERE snap_id = ?", (snap,)).fetchone()[0]
        if not got:
            con.execute("DELETE FROM snapshots WHERE snap_id = ?", (snap,))
        store.finish_run(con, run, False, f"{type(e).__name__}: {e}")
        raise


def store_period_date(con, season: int, period: int) -> str | None:
    r = con.execute("SELECT date FROM periods WHERE season = ? AND period = ?", (season, period)).fetchone()
    return r[0] if r else None


def tick(con, now: datetime, get_league, log=print, force: str | None = None) -> list[dict]:
    """The 5-minute check. get_league: a callable that loads (or returns the already loaded) league.
    force: take a snapshot of this kind now for the current period (scripts/record.py --now)."""
    if force:
        league = get_league()
        win = decision_window(league, now)
        period = win.stats_final_through if force == POST_FINAL else win.target_period
        res = record(con, league, Due(force, league.year, period, now, now + timedelta(hours=1)), now, log)
        return [res] if res else []
    plan = cached_plan(con, now)
    league = None
    if plan is None:
        league = get_league()
        plan = plan_for(league)
        save_plan(con, plan, now)
    todo = due_now(plan, done_keys(con), now)
    out = []
    for d in todo:
        league = league or get_league()
        res = record(con, league, d, now, log)
        if res:
            log(f"recorder: {d.kind} snapshot for period {d.period}: "
                + ", ".join(f"{k} {v}" for k, v in res.items() if k not in ("kind", "period")))
            out.append(res)
    sync_official(con, now, log)
    return out


def sync_official(con, now: datetime, log=print) -> None:
    """The NBA's official injury reports the re-checks need (engine/official.py), as each comes online. The snapshots
    can't be taken later and these can: a failure here only waits for the next tick."""
    try:
        todo = official.due(con, now, (now - OFFICIAL_BACK).date().isoformat())
        if todo:
            official.sync(con, todo, now, log=log)
    except Exception as e:  # noqa: BLE001
        log(f"official injury report failed: {type(e).__name__}: {e}")
