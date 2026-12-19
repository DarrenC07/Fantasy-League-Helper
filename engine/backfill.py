"""Fetch from ESPN and write to the store. Read-only toward ESPN; every write is an idempotent upsert.

Each `sync_*` function pulls one kind of data and returns how many rows it wrote, so the backfill
(scripts/backfill.py: everything ESPN still serves) and the recorder (engine/recorder.py: a small daily slice)
share one code path. Fetch helpers are thin; parsing lives in engine.espn_parse (pure, unit-tested).

What ESPN serves (checked Dec 18 2026): per-game box scores for this season and last season (kona_playercard,
league endpoint), per-game box scores and season totals for older seasons (the public, cookie-free
`leaguedefaults` endpoint of that season; the league endpoint returns nothing before last season), every team's slots for any past
scoring period (mRoster), the league activity feed back to the start of the season (/communication/, paged),
matchup scores per scoring period (mMatchupScore), NBA results (site.api.espn.com scoreboard, one day per call).
Not served: past injury tags, past return dates, past % rostered, past ESPN projections. Only the recorder can
keep those, from the day it starts.
"""
import json
import time
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

from core.config import ROOT
from engine import espn_parse as ep
from engine import store
from engine.news import mark_duplicates

POOL_LIMIT = 1000           # every NBA player ESPN lists (rostered, free agents, waivers): ~1000 entries
CARD_CHUNK = 50
KONA_CHUNK = 250
FEED_PAGE = 1000            # topics per feed request (a full page reached Oct 31 on Dec 18)
PUBLIC_SEASON = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/fba/seasons/{season}/segments/0/leaguedefaults/3"
SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={d:%Y%m%d}"
HTTP_UA = "Mozilla/5.0 (compatible; fantasy-league-helper)"
PAUSE_S = 0.15              # between public-API calls
COMMIT_EVERY = 20           # long loops commit in batches: the 5-min recorder tick must never wait on a backfill
WEB_NEWS_FILE = ROOT / "cache" / "web_news.json"
STATUS_FILE = ROOT / "cache" / "status.json"


# ---------------- fetch helpers (league endpoints through espn-api's authenticated session) ----------------

def _kona(league, flt: dict, view: str = "kona_player_info", **params) -> list[dict]:
    d = league.espn_request.league_get(params={"view": view, **params},
                                       headers={"x-fantasy-filter": json.dumps({"players": flt})})
    return d.get("players", [])


def fetch_pool(league, limit: int = POOL_LIMIT) -> list[dict]:
    """Every player ESPN lists for the league, most rostered first (sorting is required with a limit: HTTP 400
    otherwise). Carries ownership, injury tag, season splits and ESPN's projection."""
    return _kona(league, {"filterStatus": {"value": ["ONTEAM", "FREEAGENT", "WAIVERS"]}, "limit": limit,
                          "sortPercOwned": {"sortPriority": 1, "sortAsc": False}},
                 scoringPeriodId=league.scoringPeriodId)


def fetch_cards(league, ids: list[int], top_periods: int, seasons: tuple[int, ...]) -> list[dict]:
    """kona_playercard: per-game lines for the last `top_periods` scoring periods of each season served (this one
    and last), season totals for `seasons`, ESPN's projection, and injuryDetails (expected return date)."""
    extra = [f"00{s}" for s in seasons] + [f"10{league.year}"]
    out = []
    for i in range(0, len(ids), CARD_CHUNK):
        chunk = ids[i:i + CARD_CHUNK]
        out += _kona(league, {"filterIds": {"value": chunk},
                              "filterStatsForTopScoringPeriodIds": {"value": top_periods, "additionalValue": extra}},
                     view="kona_playercard")
    return out


def fetch_season_totals(league, ids: list[int], season: int) -> list[dict]:
    out = []
    for i in range(0, len(ids), KONA_CHUNK):
        # No "limit" key here: with filterIds it gives HTTP 400.
        out += _kona(league, {"filterIds": {"value": ids[i:i + KONA_CHUNK]},
                              "filterStatsForExternalIds": {"value": [season]},
                              "filterStatsForSourceIds": {"value": [0]},
                              "filterStatsForSplitTypeIds": {"value": [0]}})
    return out


def fetch_feed_page(league, offset: int, limit: int = FEED_PAGE) -> list[dict]:
    flt = {"topics": {"filterType": {"value": ["ACTIVITY_TRANSACTIONS"]}, "limit": limit,
                      "limitPerMessageSet": {"value": 25}, "offset": offset,
                      "sortMessageDate": {"sortPriority": 1, "sortAsc": False}}}
    d = league.espn_request.league_get(extend="/communication/", params={"view": "kona_league_communication"},
                                       headers={"x-fantasy-filter": json.dumps(flt)})
    return d.get("topics", [])


def http_json(url: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


# ---------------- sync functions ----------------

def sync_players_and_games(con, league, now: datetime, top_periods: int, seasons: tuple[int, ...],
                           pool: list[dict] | None = None) -> tuple[int, int, int, list[dict], dict[int, dict]]:
    """Players, per-game lines and season totals for the pool. Returns (players, games, totals, pool, cards)."""
    pool = pool if pool is not None else fetch_pool(league)
    store.upsert(con, "players", [ep.player_row(e, now) for e in pool], ("player_id",), keep=("first_seen",))
    ids = [int(e["id"]) for e in pool]
    cards = {int(c["id"]): c for c in fetch_cards(league, ids, top_periods, seasons)}
    games = [g for c in cards.values() for g in ep.game_rows(c, now)]
    store.upsert(con, "player_games", games, ("player_id", "game_id"))
    totals = [r for c in cards.values() for s in seasons if s != league.year
              for r in [ep.season_total_row(c, s)] if r]
    store.upsert(con, "season_totals", totals, ("player_id", "season"))
    con.commit()
    return len(pool), len(games), len(totals), pool, cards


def fetch_public_cards(season: int, ids: list[int], get=None) -> list[dict]:
    """Per-game lines + season totals for a past season from ESPN's public (no cookies) season endpoint."""
    import requests
    get = get or (lambda url, headers: requests.get(url, headers=headers, timeout=60))
    out = []
    for i in range(0, len(ids), CARD_CHUNK):
        flt = {"players": {"filterIds": {"value": ids[i:i + CARD_CHUNK]},
                           "filterStatsForTopScoringPeriodIds": {"value": 200, "additionalValue": [f"00{season}"]}}}
        r = get(PUBLIC_SEASON.format(season=season) + "?view=kona_playercard",
                {"x-fantasy-filter": json.dumps(flt), "User-Agent": HTTP_UA})
        r.raise_for_status()
        out += r.json().get("players", [])
        time.sleep(PAUSE_S)
    return out


def sync_older_seasons(con, ids: list[int], seasons: list[int], now: datetime) -> dict[int, tuple[int, int]]:
    """Older seasons' per-game lines and totals for these players: {season: (games, totals)}."""
    out = {}
    for s in seasons:
        cards = fetch_public_cards(s, ids)
        games = [g for c in cards for g in ep.game_rows(c, now) if g["season"] == s]
        totals = [r for c in cards for r in [ep.season_total_row(c, s)] if r]
        store.upsert(con, "player_games", games, ("player_id", "game_id"))
        store.upsert(con, "season_totals", totals, ("player_id", "season"))
        con.commit()
        out[s] = (len(games), len(totals))
    return out


def sync_schedule(con, league) -> int:
    games, periods = ep.pro_schedule_rows(league.pro_schedule, league.year)
    # Keep scoreboard results: only fill schedule columns.
    for g in games:
        con.execute("INSERT INTO nba_games(game_id, season, date, tip, period, home_id, away_id) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?) ON CONFLICT(game_id) DO UPDATE SET "
                    "period = excluded.period, tip = COALESCE(nba_games.tip, excluded.tip), "
                    "date = COALESCE(nba_games.date, excluded.date), "
                    "home_id = COALESCE(nba_games.home_id, excluded.home_id), "
                    "away_id = COALESCE(nba_games.away_id, excluded.away_id)",
                    (g["game_id"], g["season"], g["date"], store.iso(g["tip"]), g["period"], g["home_id"],
                     g["away_id"]))
    store.upsert(con, "periods", periods, ("season", "period"))
    con.commit()
    return len(games)


def sync_scoreboard(con, days: list[date], pause: float = PAUSE_S, get=http_json, log=print) -> int:
    n = 0
    for i, d in enumerate(days):
        try:
            rows = ep.scoreboard_rows(get(SCOREBOARD.format(d=d)))
        except Exception as e:  # noqa: BLE001 - one bad day must not stop a backfill
            log(f"  scoreboard {d}: {type(e).__name__}")
            continue
        for r in rows:
            con.execute("INSERT INTO nba_games(game_id, season, date, tip, home_id, away_id, home_score, away_score, "
                        "status, season_type) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(game_id) DO UPDATE SET "
                        "season = excluded.season, date = excluded.date, tip = excluded.tip, "
                        "home_id = excluded.home_id, away_id = excluded.away_id, home_score = excluded.home_score, "
                        "away_score = excluded.away_score, status = excluded.status, "
                        "season_type = excluded.season_type",
                        (r["game_id"], r["season"], r["date"], store.iso(r["tip"]), r["home_id"], r["away_id"],
                         r["home_score"], r["away_score"], r["status"], r["season_type"]))
            n += 1
        if i % COMMIT_EVERY == COMMIT_EVERY - 1:
            con.commit()
        if pause:
            time.sleep(pause)
    con.commit()
    return n


def sync_odds(con, day: date, now: datetime, get=http_json) -> int:
    """Pre-game spreads / totals / moneylines for `day`'s games (only served before tip-off)."""
    rows = ep.odds_rows(get(SCOREBOARD.format(d=day)), now)
    store.upsert(con, "game_odds", rows, ("game_id", "fetched_at", "provider"))
    con.commit()
    return len(rows)


def derive_past_periods(con, season: int) -> int:
    """Past seasons: scoring period -> date from the games their per-game lines point at."""
    rows = [dict(r) for r in con.execute(
        "SELECT pg.season, pg.period, MIN(g.date) AS date, COUNT(DISTINCT pg.game_id) AS n_games "
        "FROM player_games pg JOIN nba_games g ON g.game_id = pg.game_id "
        "WHERE pg.season = ? AND g.date IS NOT NULL GROUP BY pg.season, pg.period", (season,))]
    store.upsert(con, "periods", rows, ("season", "period"))
    con.execute("UPDATE nba_games SET period = (SELECT MIN(pg.period) FROM player_games pg "
                "WHERE pg.game_id = nba_games.game_id) WHERE season = ? AND period IS NULL", (season,))
    con.commit()
    return len(rows)


def sync_lineups(con, league, periods: list[int]) -> int:
    n = 0
    for p in periods:
        r = league.espn_request.league_get(params={"view": "mRoster", "scoringPeriodId": p})
        n += store.upsert(con, "fantasy_lineups", ep.lineup_rows(r, league.year, p),
                          ("season", "period", "team_id", "player_id"))
        con.commit()
    return n


def sync_feed(con, league, all_pages: bool, limit: int = FEED_PAGE) -> int:
    """The activity feed. all_pages: page back until a page comes back short (the whole season)."""
    n, offset = 0, 0
    while True:
        topics = fetch_feed_page(league, offset, limit)
        n += store.upsert(con, "transactions", ep.transaction_rows(topics, league.year), ("msg_id",))
        if not all_pages or len(topics) < limit:
            break
        offset += limit
    con.commit()
    return n


def sync_matchups(con, league) -> tuple[int, int]:
    d = league.espn_request.league_get(params={"view": "mMatchupScore"})
    ms, pts = ep.matchup_rows(d.get("schedule", []), league.year)
    store.upsert(con, "matchups", ms, ("season", "matchup_id"))
    store.upsert(con, "team_period_points", pts, ("season", "period", "team_id"))
    con.commit()
    return len(ms), len(pts)


def sync_standings(con, league, snap_id: int) -> int:
    teams = league.espn_request.league_get(params={"view": "mTeam"}).get("teams", [])
    n = store.upsert(con, "standings", ep.standing_rows(teams, snap_id, league.currentMatchupPeriod),
                     ("snap_id", "team_id"))
    con.commit()
    return n


def sync_espn_news(con, league, players: list[tuple[int, str]], now: datetime, pause: float = 0.0) -> tuple[int, int]:
    """ESPN news + the prop lines it ships with, one request per player. Returns (news rows, prop rows)."""
    nn = npp = 0
    for i, (pid, name) in enumerate(players):
        try:
            payload = league.espn_request.get_player_news(pid)
        except Exception:  # noqa: BLE001 - one player's news failing is not worth a failed run
            continue
        nn += store.insert_ignore(con, "news", ep.espn_news_rows(payload, pid, name, now))
        npp += store.insert_ignore(con, "player_props", ep.prop_rows(payload, pid, now))
        if i % COMMIT_EVERY == COMMIT_EVERY - 1:
            con.commit()
        if pause:
            time.sleep(pause)
    con.commit()
    return nn, npp


def name_index(con) -> dict[str, int | None]:
    """norm_name -> player_id, None when two players share the name (never guessed)."""
    out: dict[str, int | None] = {}
    for r in con.execute("SELECT player_id, norm_name FROM players"):
        out[r["norm_name"]] = None if r["norm_name"] in out else r["player_id"]
    return out


def import_web_news(con, now: datetime, path: Path = WEB_NEWS_FILE) -> int:
    """RotoWire / NBC items the live news code caches (cache/web_news.json keeps 14 days; the store keeps all)."""
    if not path.exists():
        return 0
    items = json.loads(path.read_text(encoding="utf-8")).get("items", [])
    n = store.insert_ignore(con, "news", ep.web_news_rows(items, name_index(con), now))
    con.commit()
    return n


def import_status_log(con, path: Path = STATUS_FILE) -> int:
    """The old status snapshot's change log (cache/status.json, 14 days) -> status_events. The only record of
    injury tags from before the recorder started."""
    if not path.exists():
        return 0
    log = json.loads(path.read_text(encoding="utf-8")).get("log", [])
    rows = [{"player_id": e["pid"], "at": e["at"], "old_status": e.get("old"), "new_status": e.get("new"),
             "expected_return": None, "source": "import:status.json"}
            for e in log if e.get("kind") == "status" and e.get("pid") and e.get("at")]
    n = store.insert_ignore(con, "status_events", rows)
    con.commit()
    return n


def dedupe_news(con, since: datetime | None = None) -> int:
    n = mark_duplicates(con, since)
    con.commit()
    return n


def season_days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]
