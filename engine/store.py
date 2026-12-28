"""Local SQLite store for everything the engine learns from: box scores, NBA results, fantasy lineups,
transactions, matchup scores, standings, news, and the recorder's snapshots (injury tags, return dates,
ESPN projections, % rostered, player props).

One file, cache/engine.db (gitignored, like the rest of cache/). Every write is an upsert keyed on ESPN's own
ids, so a backfill or a recorder run can repeat without duplicating anything. Times are machine-local naive
ISO strings, like the rest of the code; dates are ISO dates. Stat lines are stored as JSON keyed by espn-api's
abbreviations (PTS, FGM, STL, ...) so `core.scoring.fantasy_points(line)` scores them under the league's rules
at read time: no fantasy points are frozen into the store except ESPN's own `espn_fp` (for cross-checks).
No team or manager names are stored: teams are ESPN team ids.
"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from core.config import ROOT

DB_FILE = ROOT / "cache" / "engine.db"
SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- Latest known facts about each NBA player (ESPN player id = ESPN athlete id).
CREATE TABLE IF NOT EXISTS players (
    player_id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    norm_name TEXT NOT NULL,
    pro_team_id INTEGER,
    default_pos_id INTEGER,
    eligible_slots TEXT,              -- JSON list of ESPN slot ids
    first_seen TEXT, last_seen TEXT
);
CREATE INDEX IF NOT EXISTS players_norm ON players(norm_name);

-- Scoring period -> calendar date (current season from the pro schedule; past seasons from game dates).
CREATE TABLE IF NOT EXISTS periods (
    season INTEGER, period INTEGER, date TEXT, n_games INTEGER,
    PRIMARY KEY (season, period)
);

-- NBA games: ESPN's public scoreboard (results) and the league's pro schedule (future tips).
CREATE TABLE IF NOT EXISTS nba_games (
    game_id INTEGER PRIMARY KEY,      -- ESPN event id = the externalId on per-game stat lines
    season INTEGER, date TEXT,        -- local calendar date of the tip
    tip TEXT,                         -- local tip time
    period INTEGER,                   -- fantasy scoring period (NULL when unknown)
    home_id INTEGER, away_id INTEGER, home_score INTEGER, away_score INTEGER,
    status TEXT,                      -- STATUS_FINAL, STATUS_SCHEDULED, STATUS_POSTPONED, ...
    season_type INTEGER               -- 1 preseason, 2 regular, 3 playoffs, 5 play-in / cup
);
CREATE INDEX IF NOT EXISTS games_date ON nba_games(date);

-- One row per player per NBA game ESPN lists for him (DNPs included: minutes 0).
CREATE TABLE IF NOT EXISTS player_games (
    player_id INTEGER, game_id INTEGER,
    season INTEGER, period INTEGER, pro_team_id INTEGER,
    minutes REAL, started INTEGER,    -- started: ESPN stat 41 (GS), NULL when absent
    line TEXT,                        -- JSON {abbr: value}, counting stats only
    espn_fp REAL,                     -- ESPN's appliedTotal under the league's scoring (cross-check only)
    updated TEXT,
    PRIMARY KEY (player_id, game_id)
);
CREATE INDEX IF NOT EXISTS pg_season_period ON player_games(season, period);

-- Season totals for past seasons (skill priors): one row per player per season.
CREATE TABLE IF NOT EXISTS season_totals (
    player_id INTEGER, season INTEGER, gp INTEGER, minutes REAL, line TEXT,
    PRIMARY KEY (player_id, season)
);

-- Every fantasy team's roster slots per scoring period (who started, who sat on the bench / IR). A team's points
-- for a period = the box-score FP (player_games) of the players in starting slots: checked on all 590 team-days to
-- Dec 17 2026. mRoster's appliedStatTotal is NOT that day's FP, so it isn't stored.
CREATE TABLE IF NOT EXISTS fantasy_lineups (
    season INTEGER, period INTEGER, team_id INTEGER, player_id INTEGER,
    slot_id INTEGER,
    acquired TEXT,                    -- acquisitionDate of the roster entry
    PRIMARY KEY (season, period, team_id, player_id)
);

-- League activity feed messages: adds, drops, trades, lineup/IR slot moves (one row per message).
CREATE TABLE IF NOT EXISTS transactions (
    msg_id TEXT PRIMARY KEY, topic_id TEXT, season INTEGER,
    at TEXT, type_id INTEGER,
    player_id INTEGER, for_team INTEGER, from_id INTEGER, to_id INTEGER,
    topic_period INTEGER              -- the topic's targetId (scoring period for lineup moves)
);
CREATE INDEX IF NOT EXISTS tx_at ON transactions(at);

-- Matchups and each team's points per scoring period.
CREATE TABLE IF NOT EXISTS matchups (
    season INTEGER, matchup_id INTEGER, matchup_period INTEGER,
    home_id INTEGER, away_id INTEGER, home_total REAL, away_total REAL, winner TEXT, playoff_tier TEXT,
    PRIMARY KEY (season, matchup_id)
);
CREATE TABLE IF NOT EXISTS team_period_points (
    season INTEGER, period INTEGER, team_id INTEGER, matchup_period INTEGER, points REAL,
    PRIMARY KEY (season, period, team_id)
);

-- Snapshots taken by the recorder (or a backfill). (kind, season, period) is unique: a repeat run is a no-op.
CREATE TABLE IF NOT EXISTS snapshots (
    snap_id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT, season INTEGER, period INTEGER,
    taken_at TEXT, n_players INTEGER, note TEXT,
    UNIQUE (kind, season, period)
);

-- Per-player state at a snapshot: what can't be recovered later.
CREATE TABLE IF NOT EXISTS player_status (
    snap_id INTEGER, player_id INTEGER,
    injury_status TEXT, injured INTEGER, out_for_season INTEGER, expected_return TEXT, injury_type TEXT,
    pct_owned REAL, pct_started REAL, pct_change REAL,
    roster_status TEXT, on_team_id INTEGER, pro_team_id INTEGER,
    proj_fpg REAL, proj_gp REAL, proj_line TEXT,   -- ESPN's season projection (source 1), our scoring
    last_news TEXT,
    PRIMARY KEY (snap_id, player_id)
);

-- Injury tag changes as dated events (from snapshots, and imported from the old status log).
CREATE TABLE IF NOT EXISTS status_events (
    player_id INTEGER, at TEXT, old_status TEXT, new_status TEXT, expected_return TEXT, source TEXT,
    PRIMARY KEY (player_id, at, new_status)
);

-- Standings at each snapshot.
CREATE TABLE IF NOT EXISTS standings (
    snap_id INTEGER, team_id INTEGER,
    wins INTEGER, losses INTEGER, ties INTEGER, points_for REAL, points_against REAL,
    playoff_seed INTEGER, waiver_rank INTEGER, acq_used INTEGER,
    PRIMARY KEY (snap_id, team_id)
);

-- News items from every source, one row per source item. dup_of points at the first report of the same story.
CREATE TABLE IF NOT EXISTS news (
    uid TEXT PRIMARY KEY,             -- espn:<id> | rotowire:<id> | nbc:<slug>
    source TEXT, player_id INTEGER, player_name TEXT,
    published TEXT, date_only INTEGER,
    headline TEXT, summary TEXT,      -- headline + a short summary only, never full articles
    first_seen TEXT, dup_of TEXT
);
CREATE INDEX IF NOT EXISTS news_player ON news(player_id, published);

-- Player prop lines ESPN shows next to its news (betting provider odds), as fetched.
CREATE TABLE IF NOT EXISTS player_props (
    player_id INTEGER, fetched_at TEXT, prop_type TEXT, provider TEXT, data TEXT,
    PRIMARY KEY (player_id, fetched_at, prop_type, provider)
);

-- Pre-game betting lines from ESPN's public scoreboard (gone once a game is final: recorded pre-lock only).
-- home_spread < 0 = home team favoured. Lines are kept as fetched; one row per fetch.
CREATE TABLE IF NOT EXISTS game_odds (
    game_id INTEGER, fetched_at TEXT, provider TEXT,
    home_spread REAL, over_under REAL, home_ml INTEGER, away_ml INTEGER, details TEXT,
    PRIMARY KEY (game_id, fetched_at, provider)
);

-- The NBA's official injury report (engine/official.py): one row per report read (n_rows NULL = never published), and
-- each player's status in it. player_name '' = the team itself, while its list is NOT_SUBMITTED.
CREATE TABLE IF NOT EXISTS official_reports (
    report_at TEXT PRIMARY KEY, fetched_at TEXT, n_rows INTEGER
);
CREATE TABLE IF NOT EXISTS official_status (
    report_at TEXT, game_date TEXT, team_id INTEGER, player_name TEXT,
    player_id INTEGER, status TEXT, reason TEXT,
    PRIMARY KEY (report_at, game_date, team_id, player_name)
);

-- Log of backfill / recorder jobs.
CREATE TABLE IF NOT EXISTS runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT, job TEXT, started TEXT, finished TEXT, ok INTEGER, detail TEXT
);
"""


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") if dt else None


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    """Open (and create / migrate) the store. `":memory:"` for tests."""
    path = DB_FILE if path is None else path
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = OFF")
    if str(path) != ":memory:":
        con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)
    have = get_meta(con, "schema_version")
    if have is None:
        set_meta(con, "schema_version", str(SCHEMA_VERSION))
    elif int(have) > SCHEMA_VERSION:
        raise RuntimeError(f"cache/engine.db has schema {have}, newer than this code ({SCHEMA_VERSION}).")
    con.commit()
    return con


@contextmanager
def opened(path=None):
    con = connect(path)
    try:
        yield con
        con.commit()
    finally:
        con.close()


def get_meta(con, key: str) -> str | None:
    r = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return r[0] if r else None


def set_meta(con, key: str, value: str) -> None:
    con.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value))


def upsert(con, table: str, rows: list[dict], keys: tuple[str, ...], keep: tuple[str, ...] = ()) -> int:
    """INSERT ... ON CONFLICT(keys) DO UPDATE for every column not in keys (nor in `keep`, which keeps its first
    value, e.g. first_seen). Dict/list values become JSON."""
    if not rows:
        return 0
    cols = list(rows[0].keys())
    updates = [c for c in cols if c not in keys and c not in keep]
    sql = (f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
           f"ON CONFLICT({', '.join(keys)}) DO "
           + (f"UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in updates)}" if updates else "NOTHING"))
    con.executemany(sql, [tuple(_val(r.get(c)) for c in cols) for r in rows])
    return len(rows)


def insert_ignore(con, table: str, rows: list[dict]) -> int:
    """INSERT OR IGNORE: keeps the first version (first_seen times, news text as first published)."""
    if not rows:
        return 0
    cols = list(rows[0].keys())
    before = con.total_changes
    con.executemany(f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                    [tuple(_val(r.get(c)) for c in cols) for r in rows])
    return con.total_changes - before


def _val(v):
    if isinstance(v, (dict, list, tuple)):
        return json.dumps(v, separators=(",", ":"), sort_keys=True)
    if isinstance(v, datetime):
        return iso(v)
    if isinstance(v, bool):
        return int(v)
    return v


def load_scoring(con) -> dict[str, float] | None:
    """The league's scoring as last read from ESPN (saved by every recorder snapshot), so a backtest can run
    offline. Live runs read it from ESPN (core/league_settings.py); this copy is only for replays."""
    raw = get_meta(con, "league_scoring")
    return json.loads(raw)["scoring"] if raw else None


def save_scoring(con, scoring: dict[str, float], now: datetime, starter_slots=None, shape: dict | None = None) -> None:
    """Cache the league's scoring (and its starting slots and roster shape, when given) as read from ESPN, for
    offline replays."""
    if scoring:
        doc = {"read_at": iso(now), "scoring": scoring}
        if starter_slots:
            doc["starter_slots"] = list(starter_slots)
        if shape:
            doc["shape"] = shape
        set_meta(con, "league_scoring", json.dumps(doc, sort_keys=True))


def league_shape(settings) -> dict:
    """The roster/standings numbers replays need, from core.league_settings.LeagueSettings (read live)."""
    return {"active_cap": settings.active_cap, "ir_slots": settings.ir_slots, "playoff_teams": settings.playoff_teams,
            "top_n_bonus": settings.top_n_bonus, "acq_limit": settings.acq_limit,
            "acq_per_period": settings.acq_per_period, "regular_matchups": settings.regular_matchups,
            "final_period": settings.final_period}


def load_shape(con) -> dict:
    """The league shape saved with the scoring ({} if never saved)."""
    raw = get_meta(con, "league_scoring")
    return json.loads(raw).get("shape", {}) if raw else {}


def load_slots(con) -> list[str] | None:
    """The league's starting slots as last read from ESPN (saved with the scoring), or None."""
    raw = get_meta(con, "league_scoring")
    return json.loads(raw).get("starter_slots") if raw else None


def start_run(con, job: str, now: datetime) -> int:
    cur = con.execute("INSERT INTO runs(job, started) VALUES(?, ?)", (job, iso(now)))
    con.commit()
    return cur.lastrowid


def finish_run(con, run_id: int, ok: bool, detail: str, now: datetime | None = None) -> None:
    con.execute("UPDATE runs SET finished = ?, ok = ?, detail = ? WHERE run_id = ?",
                (iso(now or datetime.now()), int(ok), detail[:2000], run_id))
    con.commit()


def counts(con) -> dict[str, int]:
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                        "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
