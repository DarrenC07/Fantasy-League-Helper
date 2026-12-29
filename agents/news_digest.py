"""News digest: what's NEW for the players we care about, what is urgent, and
team changes ESPN's news may have missed. Read-only.

Players: ours, this week's opponent's, and the scout's top free agents (top streams + worth list).
Two consumers keep their own "last run" in cache/news_state.json, so each only flags items newer
than its own previous run, and a story already flagged from one source is not flagged again when a
second source repeats it:
- "report": the 8 AM report's `## News` section (first run ever: the last 24 h);
- "alerts": the 5-min alert poll posts URGENT items (OUT / injury / role / trade) for our players and
  our opponent's to Discord (first run ever: seeds silently, like the transaction feed).

Team changes, two ways (ESPN's feed has missed trades, e.g. Paul George's move to Boston):
1. ESPN's proTeam for every rostered player (and the scout's pool on daily runs) is compared with the
   last snapshot in cache/pro_teams.json; every change is logged there with the time it was noticed.
2. The newest RotoWire / NBC item (last 3 days) lists a team different from ESPN's proTeam: the feeds
   have it before ESPN does. Reported once per (player, team).

Status changes, cache/status.json, same seed-then-diff pattern: each watched player's ESPN
injuryStatus plus his expected return day (ESPN's expectedReturnDate, else the newest news item that
names one, parse_return_date). Flagged even when no news item says so:
- a status change (OUT -> DAY_TO_DAY, ACTIVE -> OUT, ...);
- a return pushed back (the return day moved later);
- a return day that passed while he is still OUT (Mobley's "as soon as Dec 10"), once per (player, day).
"""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from core.config import ROOT

CACHE = ROOT / "cache"
STATE_FILE = "news_state.json"
TEAMS_FILE = "pro_teams.json"
STATUS_FILE = "status.json"
WATCH_FILE = "news_watch.json"
FIRST_REPORT_HOURS = 24
FLAGGED_KEEP_DAYS = 3
CHANGE_LOG_DAYS = 14
MISMATCH_DAYS = 3
TOP_FA = 8
LINE_CHARS = 260

GROUPS = {"ours": "Our players", "opp": "Opponent", "fa": "Top free agents"}

# Tighter than news_monitor.FLAGS (whose "back" / "off the bench" also match game recaps): these
# decide what is urgent enough for Discord.
URGENT = {
    "OUT": r"\b(ruled out|will not play|won'?t play|(is|been|listed as|remains?|was|will be) out\b|"
           r"out indefinitely|out for the (season|rest)|will miss|(expected )?to miss|sidelined|"
           r"(undergo|undergoes|underwent|requires?) surgery|shut down)",
    "injury": r"\b(doubtful|questionable|game-time decision|day-to-day|week-to-week|"
              r"(suffered|sustained|exited|left|injured) .{0,40}(injury|sprain|strain|fracture|tear)|"
              r"upgraded|downgraded|cleared to (play|return)|(will|expected to) (play|return)|"
              r"return(s|ed)? to (action|the lineup)|(is|been) available)",
    "role": r"(will start|won'?t start|will not start|(enter|join|move into|moved into|rejoin)s? the starting lineup|"
            r"start(s|ing)? in place of|(move|moved|moving|demoted|relegated) to the bench|"
            r"will come off the bench|minutes (restriction|limit)|(lose|lost|losing) (his )?starting)",
    "trade": r"\b(traded|acquired (by|from)|waived|released|signed (with|a|to)|claimed off waivers)\b",
}


def urgency(text: str) -> list[str]:
    return [k for k, rx in URGENT.items() if re.search(rx, text or "", re.IGNORECASE)]


@dataclass
class WatchPlayer:
    pid: int | None
    name: str
    group: str                 # ours | opp | fa
    team: str | None = None    # ESPN proTeam


def watch_list(me, opp, fas: list[tuple[int | None, str]] = ()) -> list[WatchPlayer]:
    out, have = [], set()
    for group, roster in (("ours", me.roster), ("opp", opp.roster if opp else [])):
        for p in roster:
            if p.playerId not in have:
                have.add(p.playerId)
                out.append(WatchPlayer(p.playerId, p.name, group, getattr(p, "proTeam", None)))
    for pid, name in fas:
        if pid not in have:
            have.add(pid)
            out.append(WatchPlayer(pid, name, "fa"))
    return out


# ---------------- state ----------------

def _load(cache_dir: Path, name: str, default):
    f = cache_dir / name
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else default


def _save(cache_dir: Path, name: str, data) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / name).write_text(json.dumps(data, indent=1), encoding="utf-8")


def is_new(item, last_run: datetime | None, now: datetime, channel: str) -> bool:
    """Web items: first seen by our store after the last run (date-only RotoWire items have no time).
    ESPN items: published after the last run. First run: report = last 24 h, alerts = nothing."""
    if last_run is None:
        return channel == "report" and item.published >= now - timedelta(hours=FIRST_REPORT_HOURS)
    stamp = item.seen_at if item.seen_at is not None else item.published
    return stamp > last_run


# ---------------- team changes ----------------

def team_changes(current: dict[int, tuple[str, str]], snapshot: dict | None, now: datetime) -> tuple[list[dict], dict]:
    """Compare {pid: (name, proTeam)} with the snapshot. Returns (changes, new snapshot).
    No snapshot yet = seed quietly. Players missing from `current` keep their old entry."""
    snap = dict(snapshot or {})
    teams = {int(k): v for k, v in snap.get("teams", {}).items()}
    log = [c for c in snap.get("log", []) if datetime.fromisoformat(c["at"]) >= now - timedelta(days=CHANGE_LOG_DAYS)]
    changes = []
    for pid, (name, team) in current.items():
        old = teams.get(pid)
        if snapshot is not None and old and old[1] and team and old[1] != team:
            changes.append({"pid": pid, "name": name, "old": old[1], "new": team,
                            "at": now.isoformat(timespec="seconds")})
        teams[pid] = [name, team]
    return changes, {"saved": now.isoformat(timespec="seconds"), "teams": {str(k): v for k, v in teams.items()},
                     "log": log + changes}


# ---------------- status changes ----------------

OUT_LIKE = {"OUT", "INJURY_RESERVE", "SUSPENSION"}


def status_changes(current: dict[int, tuple[str, str, str | None]], snapshot: dict | None,
                   now: datetime) -> tuple[list[dict], dict]:
    """Compare {pid: (name, injuryStatus, return day ISO or None)} with the snapshot.
    Returns (changes, new snapshot). No snapshot yet = seed quietly. Missing players keep their entry.
    Change kinds: "status", "pushed_back", "return_passed" (each with a ready `text`)."""
    snap = dict(snapshot or {})
    players = {int(k): v for k, v in snap.get("players", {}).items()}
    log = [c for c in snap.get("log", []) if datetime.fromisoformat(c["at"]) >= now - timedelta(days=CHANGE_LOG_DAYS)]
    passed_seen = set(snap.get("passed_seen", []))
    at = now.isoformat(timespec="seconds")
    changes = []
    for pid, (name, status, ret) in current.items():
        status = status or "ACTIVE"
        old = players.get(pid)
        old_status, old_ret = (old[1], old[2]) if old else (None, None)
        if snapshot is not None and old:
            if old_status != status:
                changes.append({"pid": pid, "name": name, "kind": "status", "old": old_status, "new": status,
                                "at": at, "text": f"{name}: status {old_status} -> {status}"})
            if old_ret and ret and ret > old_ret and status in OUT_LIKE | {"DAY_TO_DAY"}:
                changes.append({"pid": pid, "name": name, "kind": "pushed_back", "old": old_ret, "new": ret, "at": at,
                                "text": f"{name}: return pushed back {_md(old_ret)} -> {_md(ret)} (still {status})"})
        keep_ret = ret or (old_ret if status in OUT_LIKE else None)
        if (snapshot is not None and keep_ret and status in OUT_LIKE and keep_ret < now.date().isoformat()
                and f"{pid}:{keep_ret}" not in passed_seen):
            passed_seen.add(f"{pid}:{keep_ret}")
            changes.append({"pid": pid, "name": name, "kind": "return_passed", "old": keep_ret, "new": status,
                            "at": at, "text": f"{name}: return day {_md(keep_ret)} has passed and he is still {status}"})
        elif snapshot is None and keep_ret and keep_ret < now.date().isoformat():
            passed_seen.add(f"{pid}:{keep_ret}")       # seeding: never flag old news
        players[pid] = [name, status, keep_ret]
    return changes, {"saved": at, "players": {str(k): v for k, v in players.items()}, "log": log + changes,
                     "passed_seen": sorted(passed_seen)[-500:]}


def status_actions(changes: list[dict], groups: dict, ir_ids: set, ir_slots: int,
                   engine: bool = False) -> tuple[list[str], str | None]:
    """What our players' status changes mean for us. Returns (loud Discord lines, re-run reason or None).

    - our IR player no longer OUT: illegal on IR; with the IR roster lock ON, ESPN blocks EVERY add until he
      is activated (or dropped). Loud line + re-run (activation options with ids).
    - our active player changes status (ruled OUT, upgraded, ...): today's lineup and the IR options change ->
      re-run; newly OUT also says whether an IR slot is open.
    - our IR player still OUT-like: nothing (the report lists it).
    The engine's re-run is posted only when it has something new (`engine`: the lines promise no more than that)."""
    lines, reasons = [], []
    ways = "The next full post has the ways to do it, with ids." if engine else \
        "Activation options with ids follow in the re-run."
    after = "A new lineup or IR move follows if it changes one." if engine else "Lineup and IR options follow in the re-run."
    for c in changes:
        if c.get("kind") != "status" or groups.get(c["pid"]) != "ours":
            continue
        name, old, new = c["name"], c["old"], c["new"]
        if c["pid"] in ir_ids:
            if new not in OUT_LIKE:
                lines.append(f"!! **IR LOCK**: {name} is {new} on our IR (no longer OUT). ESPN blocks EVERY add until "
                             f"he is activated or dropped. {ways}")
                reasons.append(f"{name} {new} on IR")
            continue
        if new in OUT_LIKE and old not in OUT_LIKE:
            free = ir_slots - len(ir_ids)
            lines.append(f"!! {name} is now {new}: IR-eligible ({'an IR slot is open' if free > 0 else 'IR is full'}"
                         f", {len(ir_ids)}/{ir_slots} used). {after}")
        reasons.append(f"{name} {old} -> {new}")
    return lines, "; ".join(reasons) or None


def _md(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%b %d")


def return_day(player, items, now: datetime | None = None) -> str | None:
    """His return day (ISO), snapped to his next actual game: ESPN's expectedReturnDate while it is ahead, else the
    newest news item naming a day that hasn't passed (ir_options.next_return, the IR agent's rule). Snapping
    matters: "rested Monday" -> back Tuesday, but with no game Tuesday a later day isn't a pushed-back return."""
    from agents.ir_options import next_return
    if now is None:   # judge "passed" against the news itself when no clock is given (pure callers, tests)
        stamps = [i.published for i in items]
        now = min(stamps) if stamps else datetime.min
    d, _ = next_return(items, now, getattr(player, "expected_return_date", None))
    return next_game_day(player, d).isoformat() if d else None


def next_game_day(player, d):
    """First day on or after `d` his team plays (his ESPN schedule), else `d`."""
    days = sorted(g["date"].date() for g in (getattr(player, "schedule", None) or {}).values()
                  if isinstance(g, dict) and isinstance(g.get("date"), datetime))
    return next((x for x in days if x >= d), d)


def feed_mismatch(w: WatchPlayer, web_items, now: datetime) -> object | None:
    """Newest web item (last MISMATCH_DAYS) listing him on a team other than ESPN's proTeam."""
    if not w.team:
        return None
    for i in web_items:     # newest first
        if i.published < now - timedelta(days=MISMATCH_DAYS):
            break
        if i.team:
            return i if i.team != w.team else None
    return None


# ---------------- digest ----------------

@dataclass
class Entry:
    player: WatchPlayer
    item: object               # news_monitor.NewsItem
    urgent: list[str]

    def line(self) -> str:
        i, p = self.item, self.player
        when = f"{i.published:%b %d}" if i.date_only else f"{i.published:%a %b %d %H:%M}"
        tag = f"[{'/'.join(self.urgent)}] " if self.urgent else ""
        head = i.headline.rstrip(" .")
        story = f" {i.story}" if i.story and i.story[:60] not in i.headline else ""
        text = f"{head}.{story}"
        if len(text) > LINE_CHARS:
            text = text[: LINE_CHARS - 3].rstrip() + "..."
        return f"{tag}**{p.name}**: {text} ({i.source}, {when})"


@dataclass
class NewsDigest:
    channel: str
    since: datetime | None
    entries: list[Entry] = field(default_factory=list)
    quiet: dict[str, int] = field(default_factory=dict)   # new but not urgent (recaps etc.), per group
    changes: list[dict] = field(default_factory=list)     # ESPN proTeam changes (watch players)
    status: list[dict] = field(default_factory=list)      # status / return-day changes (watch players)
    mismatches: list[tuple[WatchPlayer, object]] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    seeded: bool = False
    groups: dict[str, str] = field(default_factory=dict)  # pid -> group, for team changes

    def urgent(self, groups=("ours", "opp")) -> list[Entry]:
        return [e for e in self.entries if e.urgent and e.player.group in groups]


def build_digest(channel: str, watch: list[WatchPlayer], news: dict, web: dict, now: datetime,
                 state: dict, changes: list[dict]) -> tuple[NewsDigest, dict]:
    """Pure core. `news[pid]` = merged, deduped NewsItems (newest first); `web[pid]` = raw WebItems
    (for the team check). `state` is this channel's saved state. Returns (digest, new state)."""
    from agents.news_monitor import NewsItem, same_story

    last = datetime.fromisoformat(state["last_run"]) if state.get("last_run") else None
    d = NewsDigest(channel, last, seeded=last is None and channel == "alerts")
    flagged = [f for f in state.get("flagged", [])
               if datetime.fromisoformat(f["at"]) >= now - timedelta(days=FLAGGED_KEEP_DAYS)]
    mism_seen = set(state.get("mismatch_seen", []))
    old = [(f["who"], NewsItem(datetime.fromisoformat(f["at"]), f["head"], f.get("story", ""),
                               date_only=f.get("date_only", False))) for f in flagged]
    for w in watch:
        for i in news.get(w.pid, []):
            if not is_new(i, last, now, channel):
                continue
            if any(who == w.pid and same_story(o, i) for who, o in old):
                continue           # flagged before, now repeated by another source
            u = urgency(f"{i.headline} {i.story}")
            if u:   # news_monitor's broad flags also hit recaps ("off the bench", "back"): urgent only
                d.entries.append(Entry(w, i, u))
                old.append((w.pid, i))
                flagged.append({"who": w.pid, "at": i.published.isoformat(timespec="seconds"), "head": i.headline,
                                "story": i.story[:240], "date_only": i.date_only})
            else:
                d.quiet[w.group] = d.quiet.get(w.group, 0) + 1
        m = feed_mismatch(w, web.get(w.pid, []), now)
        if m is not None and f"{w.pid}:{m.team}" not in mism_seen:
            mism_seen.add(f"{w.pid}:{m.team}")
            if not d.seeded:
                d.mismatches.append((w, m))
    d.groups = {w.pid: w.group for w in watch}
    d.changes = [c for c in changes if c["pid"] in d.groups]
    if d.seeded:
        d.entries, d.quiet = [], {}
    order = {"ours": 0, "opp": 1, "fa": 2}
    d.entries.sort(key=lambda e: (order[e.player.group], not e.urgent, -e.item.published.timestamp()))
    new_state = {"last_run": now.isoformat(timespec="seconds"), "flagged": flagged,
                 "mismatch_seen": sorted(mism_seen)[-500:]}
    return d, new_state


# ---------------- live wiring ----------------

def current_teams(league, extra: dict | None = None) -> dict[int, tuple[str, str]]:
    """{pid: (name, ESPN proTeam)} for every rostered player, plus `extra` (e.g. the scout's FA pool)."""
    out = dict(extra or {})
    for t in league.teams:
        for p in t.roster:
            out[p.playerId] = (p.name, p.proTeam)
    return out


def pool_teams(pool) -> dict[int, tuple[str, str]]:
    """The scout's FA/waiver Assets -> {pid: (name, proTeam)}."""
    return {a.player_id: (a.name, a.view.pro_team) for a in pool
            if a.player_id is not None and a.view is not None and a.view.pro_team}


def save_watch(matchup: int, opp, fas: list[tuple[int | None, str]], now: datetime, cache_dir: Path = CACHE) -> None:
    """Daily run -> the alert poll: this week's opponent and the scout's top free agents."""
    _save(cache_dir, WATCH_FILE, {"saved": now.isoformat(timespec="seconds"), "matchup": matchup,
                                  "opp_id": opp.team_id if opp else None, "fas": [list(x) for x in fas]})


def opponent(league, me, cache_dir: Path = CACHE):
    """This matchup's opponent: from the daily run's watch file when it is for this matchup, else ESPN."""
    w = _load(cache_dir, WATCH_FILE, {})
    if w.get("matchup") == league.currentMatchupPeriod and w.get("opp_id") is not None:
        return next((t for t in league.teams if t.team_id == w["opp_id"]), None)
    for b in league.box_scores():
        if me in (b.home_team, b.away_team):
            return b.away_team if b.home_team == me else b.home_team
    return None


def top_free_agents(scout) -> list[tuple[int | None, str]]:
    seen, out = set(), []
    for m in list(getattr(scout, "worth", [])) + list(getattr(scout, "top_streams", [])):
        if m.add.name not in seen:
            seen.add(m.add.name)
            out.append((m.add.player_id, m.add.name))
    return out[:TOP_FA]


@dataclass
class _NoNews:
    """Stand-in when ESPN news wasn't fetched (alert polls): web items only."""
    name: str
    news: list = field(default_factory=list)


def run_news(league, me, opp, fas, now: datetime, channel: str, cache_dir: Path = CACHE,
             espn_news: bool = True, extra_teams: dict | None = None, espn_info: dict | None = None) -> NewsDigest:
    """Fetch ESPN news for the watch list (one request per player, so the alert poll passes
    espn_news=False and relies on the web feeds), merge with web news, update the team snapshot."""
    from agents import web_news
    from agents.news_monitor import recent_news

    watch = watch_list(me, opp, fas)
    players = {w.pid: w for w in watch}
    info = dict(espn_info or {})    # already fetched this run (projection adjustments)
    if espn_news and players:
        ids = [pid for pid in players if pid is not None and pid not in info]
        got = league.player_info(playerId=ids, include_news=True) if ids else []
        info |= {p.playerId: p for p in (got if isinstance(got, list) else [got] if got else [])}
    news, web = {}, {}
    pool = extra_teams or {}
    for w in watch:
        src = info.get(w.pid) or _NoNews(w.name)
        w.team = w.team or getattr(src, "proTeam", None) or pool.get(w.pid, (None, None))[1]
        news[w.pid] = recent_news(src, days=3, now=now)
        web[w.pid] = web_news.items_for(w.name, now - timedelta(days=MISMATCH_DAYS))

    snapshot = _load(cache_dir, TEAMS_FILE, None)
    changes, snap = team_changes(current_teams(league, extra_teams), snapshot, now)
    _save(cache_dir, TEAMS_FILE, snap)

    rosters = {p.playerId: p for t in (me, opp) if t is not None for p in t.roster}
    cur_status = {}
    for w in watch:
        src = info.get(w.pid) or rosters.get(w.pid)
        if src is not None and w.pid is not None:
            cur_status[w.pid] = (w.name, getattr(src, "injuryStatus", None), return_day(src, news.get(w.pid, []), now))
    st_changes, st_snap = status_changes(cur_status, _load(cache_dir, STATUS_FILE, None), now)
    _save(cache_dir, STATUS_FILE, st_snap)

    all_state = _load(cache_dir, STATE_FILE, {})
    if channel == "report":   # the report lists every change noticed since its last run (alerts included)
        last = all_state.get("report", {}).get("last_run")
        cut = datetime.fromisoformat(last) if last else now - timedelta(hours=FIRST_REPORT_HOURS)
        changes = [c for c in snap["log"] if datetime.fromisoformat(c["at"]) > cut]
    d, st = build_digest(channel, watch, news, web, now, all_state.get(channel, {}), changes)
    if channel == "report":   # every status change since the last report, alert polls included
        st_changes = [c for c in st_snap["log"] if datetime.fromisoformat(c["at"]) > cut]
    d.status = [c for c in st_changes if c["pid"] in d.groups]
    all_state[channel] = st
    _save(cache_dir, STATE_FILE, all_state)

    if web_news.ACTIVE is not None:
        names = [n for n in league.player_map.values() if isinstance(n, str)]
        d.unmatched = web_news.ACTIVE.match(names)
        web_news.ACTIVE.save()
    d.errors = list(web_news.LAST_ERRORS)
    return d


# ---------------- rendering ----------------

def change_text(c: dict, groups: dict) -> str:
    who = {"ours": "OUR player ", "opp": "opponent's "}.get(groups.get(c["pid"]), "")
    return f"Team change: {who}{c['name']} {c['old']} -> {c['new']} (ESPN, noticed {c['at'][5:16].replace('T', ' ')})"


def mismatch_text(w: WatchPlayer, i) -> str:
    who = {"ours": "OUR player ", "opp": "opponent's "}.get(w.group, "")
    return (f"Team change? {i.source} lists {who}{w.name} with {i.team} ({i.published:%b %d}); ESPN still says "
            f"{w.team}. Check before relying on his schedule.")


def news_lines(d: NewsDigest) -> list[str]:
    """Markdown for the report's ## News section."""
    since = f"since the last report ({d.since:%a %H:%M})" if d.since else f"last {FIRST_REPORT_HOURS} h (first run)"
    out = [f"New items {since}. Sources: ESPN, RotoWire, NBC Sports; one story from several sources is shown once.", ""]
    team = [f"- **{change_text(c, d.groups)}**" for c in d.changes] + \
           [f"- **{mismatch_text(w, i)}**" for w, i in d.mismatches]
    if team:
        out += ["**Team changes**", ""] + team + [""]
    if d.status:
        out += ["**Status changes** (ESPN status / return day, even without a news item)", ""]
        out += [f"- {status_text(c, d.groups)}" for c in d.status] + [""]
    for g, title in GROUPS.items():
        es = [e for e in d.entries if e.player.group == g]
        quiet = d.quiet.get(g, 0)
        if not es and not quiet:
            continue
        out += [f"**{title}**", ""] + [f"- {e.line()}" for e in es]
        if quiet:
            out.append(f"- ({quiet} other new item(s): game recaps, nothing flagged)")
        out.append("")
    if not d.entries and not team and not d.status and not any(d.quiet.values()):
        out += ["Nothing new.", ""]
    for e in d.errors:
        out.append(f"- Feed problem: {e}")
    if d.unmatched:
        out.append(f"- {len(d.unmatched)} feed name(s) matched no single league player (kept out, listed in "
                   f"cache/web_news.json): {', '.join(d.unmatched[:5])}{'...' if len(d.unmatched) > 5 else ''}")
    return out


def status_text(c: dict, groups: dict) -> str:
    who = {"ours": "OUR ", "opp": "opponent's "}.get(groups.get(c["pid"]), "")
    return f"{who}{c['text']} (noticed {c['at'][5:16].replace('T', ' ')})"


def summary_line(d: NewsDigest) -> str | None:
    u = d.urgent()
    ours = [c for c in d.status if d.groups.get(c["pid"]) in ("ours", "opp")]
    n = len(u) + len(d.changes) + len(d.mismatches) + len(ours)
    if not n:
        return None
    first = (change_text(d.changes[0], d.groups) if d.changes else mismatch_text(*d.mismatches[0]) if d.mismatches
             else status_text(ours[0], d.groups) if ours else u[0].line())
    return f"News: {n} urgent item(s) for us/opponent. {first[:220]}" + (" (more in report)" if n > 1 else "")


def alert_text(d: NewsDigest) -> str | None:
    """Discord message for the alert poll: urgent items + team changes, ours and the opponent's only."""
    lines = [f"- {change_text(c, d.groups)}" for c in d.changes if d.groups.get(c["pid"]) in ("ours", "opp")]
    lines += [f"- {mismatch_text(w, i)}" for w, i in d.mismatches if w.group in ("ours", "opp")]
    lines += [f"- {status_text(c, d.groups)}" for c in d.status if d.groups.get(c["pid"]) in ("ours", "opp")]
    for e in d.urgent():
        who = "OURS" if e.player.group == "ours" else "OPP"
        lines.append(f"- {who} {e.line()}")
    return ("**News** (our players / opponent):\n" + "\n".join(lines)) if lines else None
