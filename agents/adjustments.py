"""News -> projection adjustments, live wiring. Read-only toward ESPN.

`activate(league, win, now)` (daily run, player_check) builds one `Record` per player: rostered
players league-wide plus the scout's FA/waiver pool. Requests: last season's GP for players not yet in
cache/last_season.json (one kona call, `filterStatsForExternalIds`: espn-api drops other seasons'
splits), and one `player_info` call for every game log (~360 players in about 2 s). News: the RotoWire /
NBC store (cache/web_news.json, 14 days; web_news must be activated first) for everyone, plus ESPN's feed
for `news_ids` (ours + this week's opponent: one request each). The daily run hands those ESPN players to
the news digest (`espn_info`), so they are fetched once per run.

While active, `apply(asset)` (called by waiver_scout.asset_from_player, the adapter every agent uses)
sets the asset's availability and per-period multipliers, so the scout's ros_value and Replacement,
the trade analyst's raw / VOR / lineup gain, IR options and the league watcher all move together.
The daily run saves the records to cache/adjustments.json; the 5-min alert poll loads that file
(`load_cached`) instead of making requests. Unit tests never activate it.
"""
import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from core.availability import (MOVED, Adjustment, about_player, availability, is_rest, period_weights,
                               rest_pattern, role_kind, role_multiplier, team_games_through)
from core.config import ROOT

CACHE = ROOT / "cache"
LAST_SEASON_FILE = "last_season.json"
ADJ_FILE = "adjustments.json"
NEWS_DAYS = 14
GP_STAT = "42"          # ESPN stat id for games played
KONA_CHUNK = 250


@dataclass
class Record:
    """What `apply` needs per player (JSON-safe, so the alert poll can reuse the daily run's)."""
    name: str
    rate: float = 1.0
    pw: dict[int, float] = field(default_factory=dict)
    why: str = ""
    lines: list[str] = field(default_factory=list)
    owner: str = ""                  # fantasy team, or FA / WAIVERS
    change: float | None = 0.0       # ROS value after / before - 1 (from the target day); None = no games left

    def to_dict(self) -> dict:
        d = asdict(self)
        d["pw"] = {str(k): v for k, v in self.pw.items()}
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Record":
        d = dict(d)
        d["pw"] = {int(k): v for k, v in d.get("pw", {}).items()}
        return cls(**d)


@dataclass
class Adjustments:
    built: datetime
    target_period: int
    ros_from: int
    records: dict[str, Record] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    full: dict[str, Adjustment] = field(default_factory=dict, repr=False)   # this run only (not cached)
    espn_info: dict = field(default_factory=dict, repr=False)               # pid -> Player with ESPN news

    @property
    def typical(self) -> float:
        """Median ROS change across all players: availability lowers nearly everyone a little, and only
        movement against the field changes a decision."""
        import statistics
        ch = [r.change for r in self.records.values() if r.change is not None]
        return statistics.median(ch) if ch else 0.0

    def relative(self, r: Record) -> float:
        return (1 + r.change) / (1 + self.typical) - 1

    def moved(self, threshold: float = MOVED) -> list[Record]:
        """Players whose ROS value moved more than `threshold` against the league median."""
        return sorted((r for r in self.records.values() if r.change is not None and abs(self.relative(r)) > threshold),
                      key=self.relative)


ACTIVE: Adjustments | None = None


def deactivate() -> None:
    global ACTIVE
    ACTIVE = None


def get(name: str) -> Record | None:
    return ACTIVE.records.get(name) if ACTIVE is not None else None


def apply(asset):
    r = get(asset.name)
    if r is not None:
        asset.availability, asset.pw, asset.adj = r.rate, dict(r.pw), r
    return asset


def period_weight(name: str, period: int) -> float:
    r = get(name)
    return r.pw.get(period, 1.0) if r is not None else 1.0


def why(*names: str) -> str:
    """'Name: avail 82%, role x1.20 (start) to Dec 20' for each name with a record, for proposal text."""
    parts = [f"{n}: {r.why}" for n in names for r in [get(n)] if r is not None and r.why]
    return "; ".join(parts)


# ---------------- pure: one player's adjustment (unit-tested) ----------------

def build_adjustment(name: str, gp: int, team_periods: set[int], through: int, last_gp: int | None,
                     status_weight: float, log, news: list, day_of, base_fp: float | None,
                     future: dict[int, date], today: date, game_days: set[int] | None = None) -> Adjustment:
    """`news`: (published date, headline, text) newest first, last NEWS_DAYS days. `future`: his
    remaining scheduled games (period -> date). `team_periods`: his current team's schedule.
    `game_days`: past team game days from his own splits (DNPs included); default = team_periods."""
    av = availability(gp, team_games_through(team_periods, through), last_gp, status_weight)
    role = None
    for pub, head, text in news:
        kind = role_kind(f"{head} {text}") if about_player(name, head, text) else None
        if kind:
            r = role_multiplier(kind, pub, head, f"{head}. {text}", log, day_of, base_fp)
            if r.expires >= today:
                role = r
            break           # newest role item only: an older one was superseded
    rest = rest_pattern(log, game_days if game_days else team_periods, through,
                        sum(1 for _, h, t in news if is_rest(f"{h} {t}")))
    adj = Adjustment(name, av, role, rest)
    adj.period_weights = period_weights(role, rest, future, team_periods, today)
    return adj


def value_change(rate: float, pw: dict[int, float], periods: list[int], ros_from: int) -> float | None:
    """ROS value after adjustments / before - 1, over his remaining games (`periods`, from the target day).
    None when he has no games left (unsigned free agents): nothing to compare."""
    if not periods:
        return None
    after = sum(pw.get(p, 1.0) * (rate if p >= ros_from else 1.0) for p in periods)
    return after / len(periods) - 1


# ---------------- live ----------------

def last_season_gp(league, ids: list[int], cache_dir: Path = CACHE) -> dict[int, int | None]:
    """{pid: GP last season, None = no NBA games}. Cached for good (last season's stats are final)."""
    prev = league.year - 1
    f = cache_dir / LAST_SEASON_FILE
    data = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    if data.get("season") != prev:
        data = {"season": prev, "gp": {}}
    have = data["gp"]
    missing = [i for i in ids if str(i) not in have]
    for k in range(0, len(missing), KONA_CHUNK):
        chunk = missing[k:k + KONA_CHUNK]
        # No "limit" key: with it ESPN answers HTTP 400.
        flt = {"players": {"filterIds": {"value": chunk},
                           "filterStatsForExternalIds": {"value": [prev]},
                           "filterStatsForSourceIds": {"value": [0]},
                           "filterStatsForSplitTypeIds": {"value": [0]}}}
        d = league.espn_request.league_get(params={"view": "kona_player_info"},
                                           headers={"x-fantasy-filter": json.dumps(flt)})
        for e in d.get("players", []):
            pl = e.get("player", {})
            gp = None          # no split at all: no NBA season last year (rookie)
            for s in pl.get("stats", []):
                if s.get("seasonId") == prev and s.get("statSourceId") == 0 and s.get("statSplitTypeId") == 0:
                    gp = int((s.get("stats") or {}).get(GP_STAT) or 0)   # split without GP = lost season (0)
            have[str(e.get("id", pl.get("id")))] = gp
        for i in chunk:
            have.setdefault(str(i), None)
    cache_dir.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data), encoding="utf-8")
    return {i: have.get(str(i)) for i in ids}


def team_periods_map(league) -> dict[str, set[int]]:
    from espn_api.basketball.constant import PRO_TEAM_MAP
    return {PRO_TEAM_MAP[tid]: {int(k) for k in sched if str(k).isdigit()}
            for tid, sched in league.pro_schedule.items() if tid in PRO_TEAM_MAP}


def news_items(player, now: datetime) -> list[tuple[date, str, str]]:
    """(date, headline, story) newest first: ESPN (when `player` carries its news) + RotoWire / NBC, deduped."""
    from agents.news_monitor import recent_news
    return [(i.published.date(), i.headline, i.story) for i in recent_news(player, days=NEWS_DAYS, now=now)]


@dataclass
class _WebOnly:
    name: str
    news: list = field(default_factory=list)


def activate(league, win, now: datetime, pool=None, cache_dir: Path = CACHE,
             news_ids: list[int] = ()) -> Adjustments:
    """Build and activate adjustments for every rostered player plus `pool` ((Player, status, clears) from
    fetch_pool; fetched here when None). `news_ids`: players whose ESPN news is fetched too (ours + the
    opponent's). Saves cache/adjustments.json for the alert poll."""
    global ACTIVE
    from agents.waiver_scout import fetch_pool, matchup_periods
    from core.consistency import game_log
    from core.models import PlayerView
    from core.projection import STATUS_WEIGHT, form_fp
    from core.schedule import period_date

    ACTIVE = None   # build from raw values
    owner: dict[int, str] = {}
    players = {}
    for t in league.teams:
        for p in t.roster:
            players[p.playerId] = p
            owner[p.playerId] = t.team_name
    if pool is None:
        pool = fetch_pool(league)
    for p, status, _ in pool:
        if p.playerId not in players:
            players[p.playerId] = p
            owner[p.playerId] = status

    ids = list(players)
    notes = []
    try:
        last = last_season_gp(league, ids, cache_dir)
    except Exception as e:  # noqa: BLE001 - no last season: this season's rate + default prior
        last = {}
        notes.append(f"last season's GP unavailable ({type(e).__name__}); used the default prior")
    logs = {}
    try:
        got = league.player_info(playerId=ids) or []
        logs = {pl.playerId: pl for pl in (got if isinstance(got, list) else [got])}
    except Exception as e:  # noqa: BLE001
        notes.append(f"game logs unavailable ({type(e).__name__}): no role / rest adjustments")

    espn = {}
    if news_ids:
        try:
            got = league.player_info(playerId=list(news_ids), include_news=True) or []
            espn = {pl.playerId: pl for pl in (got if isinstance(got, list) else [got])}
        except Exception as e:  # noqa: BLE001
            notes.append(f"ESPN news unavailable ({type(e).__name__}): web news only")

    through = win.stats_final_through
    d1 = period_date(league, 1) or now.date()

    def day_of(period: int) -> date:
        return d1 + timedelta(days=period - 1)

    today = day_of(win.target_period)
    week, _, ros_from = matchup_periods(league, win, now)
    teams = team_periods_map(league)
    adj = Adjustments(now, win.target_period, ros_from, notes=notes, espn_info=espn)
    for pid, p in players.items():
        v = PlayerView.from_espn(p, league.year)
        src = logs.get(pid, p)
        log = [g for g in game_log(src, league.year) if g.period <= through] if pid in logs else []
        tp = teams.get(p.proTeam, set())
        future = {int(k): day_of(int(k)) for k in p.schedule if str(k).isdigit() and int(k) >= win.target_period}
        days = {int(k) for k in src.stats if str(k).isdigit()} if pid in logs else None
        a = build_adjustment(p.name, v.gp, tp, through, last.get(pid), STATUS_WEIGHT.get(v.injury, 1.0),
                             log, news_items(espn.get(pid) or _WebOnly(p.name), now), day_of, form_fp(v),
                             future, today, days)
        rate = a.avail.rate if a.avail else 1.0
        adj.full[p.name] = a
        adj.records[p.name] = Record(p.name, rate, a.period_weights, a.why(), a.lines(), owner[pid],
                                     ch if (ch := value_change(rate, a.period_weights, sorted(future), ros_from)) is None
                                     else round(ch, 4))
    ACTIVE = adj
    save(adj, cache_dir)
    return adj


def save(adj: Adjustments, cache_dir: Path = CACHE) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / ADJ_FILE).write_text(json.dumps({
        "built": adj.built.isoformat(timespec="seconds"), "target_period": adj.target_period,
        "ros_from": adj.ros_from, "notes": adj.notes,
        "records": {n: r.to_dict() for n, r in adj.records.items()}}, indent=1), encoding="utf-8")


def load_cached(now: datetime, cache_dir: Path = CACHE, max_age_hours: int = 36) -> Adjustments | None:
    """The alert poll: reuse the daily run's records (no requests). Too old or missing: stay inactive."""
    global ACTIVE
    f = cache_dir / ADJ_FILE
    if not f.exists():
        return None
    d = json.loads(f.read_text(encoding="utf-8"))
    built = datetime.fromisoformat(d["built"])
    if now - built > timedelta(hours=max_age_hours):
        return None
    ACTIVE = Adjustments(built, d["target_period"], d["ros_from"],
                         {n: Record.from_dict(r) for n, r in d["records"].items()}, d.get("notes", []))
    return ACTIVE


# ---------------- report ----------------

OTHERS_SHOWN = 10


def report_lines(adj: Adjustments, focus: dict[str, str] | None = None) -> list[str]:
    """Markdown for the report's ## Projection adjustments section. Every mover (more than MOVED against the
    league median) we can act on is listed with its reasons: `focus` = name -> "ours" / "opp" / "fa" /
    "proposal". Availability spreads the whole league (in a live league ~200 of ~360 players moved 10%+), so other
    teams' movers are one line: the count and the OTHERS_SHOWN biggest."""
    focus = focus or {}
    moved = adj.moved()
    from core.availability import FLOOR
    out = [f"Rest-of-season values include availability (this season's GP / team games blended with last "
           f"season's GP / 82, floor {FLOOR:.0%}), role multipliers backed by the game log, and back-to-back "
           f"rest patterns. The typical player's ROS value moved {adj.typical:+.0%}; listed: the "
           f"{len(moved)} who moved more than {MOVED:.0%} against that (from period {adj.target_period}). "
           f"ROS = raw change, vs field = against the median.", ""]
    order = {"ours": 0, "opp": 1, "proposal": 2, "fa": 3}
    mine = sorted((r for r in moved if r.name in focus), key=lambda r: (order.get(focus[r.name], 4), adj.relative(r)))
    for r in mine:
        tag = {"ours": "OURS ", "opp": "OPP ", "proposal": "IN A PROPOSAL ", "fa": "TOP FA "}.get(focus[r.name], "")
        out.append(f"- {tag}**{r.name}** ({r.owner}): ROS {r.change:+.0%}, vs field {adj.relative(r):+.0%}. "
                   + "; ".join(r.lines))
    if not mine:
        out.append("- None of ours, the opponent's, the top free agents or the proposal players.")
    rest = sorted((r for r in moved if r.name not in focus), key=lambda r: -abs(adj.relative(r)))
    if rest:
        out.append(f"- Rest of the league: {len(rest)} more, biggest: "
                   + ", ".join(f"{r.name} {adj.relative(r):+.0%} ({r.why})" for r in rest[:OTHERS_SHOWN]))
    shown = {r.name for r in mine}
    active_roles = [r for r in adj.records.values() if "role x" in r.why and r.name not in shown
                    and r.change is not None]
    if active_roles:
        out += ["", "Smaller role / rest multipliers in effect: "
                + "; ".join(f"{r.name} ({r.why})" for r in active_roles)]
    out += [f"- Note: {n}" for n in adj.notes]
    return out
