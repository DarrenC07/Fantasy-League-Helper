"""The news digest on the engine's store: what is new about our players, the opponent's and the free agents worth most to us.
Read-only.

Every source is read from one place, the store's news (ESPN's items as the runs fetch them, RotoWire's and NBC's as the web
feeds bring them; a story several sources have is one story), and a status means what it means for the lineup
(engine/news_tags): `read()` takes the sentence about the player himself. A box-score recap is never flagged: the injury it
mentions is a teammate's, or known already.

What makes an item news: it is new since the last run of its channel, and it says something the last one about him didn't.
Of several statuses for one game the latest counts, a status for a game day that is over is only counted as routine, and the
same status for the same game from another source is no news.

Two channels keep their own state in cache/news_state.json, in the older digest's format (agents/news_digest), so either
can take over from the other: "report" (every full run) and "alerts" (the 5-minute poll, for our players and the opponent's).
What an alert has posted is marked in the report (`Entry.said`) and left out of the post, and what a post has said (`remember`)
isn't alerted again. Changes of ESPN's own tag, of a return day and of a player's NBA team come from the same snapshots as before.
"""
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from agents import news_digest as nd
from agents import web_news
from core.config import ROOT
from engine import backfill as bf
from engine.injuries import severity
from engine.news import same_story
from engine.news_tags import _BOX_SCORE, NewsTags, _clean, absence_until, game_day, parse

CACHE = ROOT / "cache"
REACH = timedelta(hours=24)         # an item published longer ago is no news, whenever we got it
KEEP = timedelta(days=3)            # how long what was said is remembered
ROUTINE = frozenset({"PROBABLE"})   # he is expected to play: nothing changes

_SENTENCE = re.compile(r"(?<!\bJr)(?<!\bSr)(?<!\bSt)(?<!\b[A-Z])[.!?]\s+")
_LEFT = re.compile(r"\b(?:won't|will not) return\b|\b(?:questionable|doubtful|unlikely) to return\b"
                   r"|\bruled out for the (?:rest|remainder) of \w+day's\b"
                   r"|\b(?:went|heads?|headed) to the locker room\b|\b(?:exited|exits|departed|left (?:early|the (?:game|contest|floor|court)|\w+day's))\b")
_BACK_IN = re.compile(r"\breturn(?:ed|s) to (?:the |\w+day's )(?:game|contest)\b|\breturned and started the second half\b")
_SEASON = re.compile(r"\b(?:out for|miss|end(?:s|ed|ing)?) (?:the (?:rest|remainder) of )?(?:the|his) season\b|\bseason-ending\b")
_HURT = re.compile(r"\b(?:day|week|month)-to-(?:day|week|month)\b|\bout indefinitely\b|\bmiss (?:\w+ )?time\b|\bdiagnosed with\b"
                   r"|\b(?:undergo|undergoes|underwent|requires?|needs?) (?:\w+ )*surgery\b")
_BACK_SOON = re.compile(r"\b(?:expected|targeting|aiming|hop(?:es?|ing)|on track|set|slated) .{0,40}\b(?:return|be back)\b")
_ROLE = re.compile(r"\b(?:will|won't|will not) start\b|\bstart(?:s|ing)? in place of\b|\bwill come off the bench\b"
                   r"|\b(?:in|enter|enters|joins?|rejoins?|moved? into) the starting (?:lineup|five)\b"
                   r"|\b(?:move|moved|moving|demoted|relegated) to the bench\b|\bminutes (?:restriction|limit)\b")
_TRADE = re.compile(r"\b(?:traded|acquired (?:by|from)|waived|released|signed (?:with|a|to)|claimed off waivers)\b")


@dataclass
class Item:
    uid: str
    at: datetime                    # when it was known: published, or first seen when the source gives only a date
    published: datetime
    headline: str
    story: str
    source: str                     # "ESPN+RotoWire" when several have it
    date_only: bool
    label: str                      # what it says, in a word or two
    tag: str | None = None          # the status it gives him ...
    day: str | None = None          # ... and the game day that is for (None: no single game)


@dataclass
class Reading:
    label: str
    tag: str | None = None
    day: str | None = None


def about_him(source: str, headline: str, summary: str) -> str:
    """The sentence with the news. RotoWire's headline is a teaser ("Not playing Saturday"): its first sentence has it."""
    return f"{headline}. {_SENTENCE.split(summary or '', maxsplit=1)[0]}" if source == "RotoWire" else headline or ""


def read(text: str, published: datetime) -> Reading | None:
    """What an item says, None when nothing changes for him."""
    t = _clean(text)
    if _LEFT.search(t):                             # also in a recap's headline: it is his own
        return Reading("left the game")
    if _BOX_SCORE.search(t):
        return None
    if _BACK_IN.search(t):
        return Reading("back in the game")
    if _SEASON.search(t):
        return Reading("OUT for the season", "OUT")
    hit = parse(text)
    if _ROLE.search(t) and (hit is None or hit[0] == "AVAILABLE"):
        return Reading("role")
    if hit:
        tag, weekday = hit
        return None if tag in ROUTINE else Reading(tag, tag, game_day(published, weekday) if weekday is not None else None)
    if until := absence_until(text, published):
        return Reading(f"OUT until about {datetime.fromisoformat(until):%b %d}", "OUT")
    return next((Reading(label) for label, p in (("trade", _TRADE), ("injury", _HURT), ("return", _BACK_SOON)) if p.search(t)), None)


@dataclass
class Entry(nd.Entry):
    said: bool = False              # report: an alert has posted it already


# ---------------- what was said before ----------------

def _flag(pid: int, at: datetime, tag: str | None = None, day: str | None = None, item: Item | None = None) -> dict:
    """One thing said about a player, as cache/news_state.json keeps it (the older digest reads who, at, head, story)."""
    f = {"who": pid, "at": at.isoformat(timespec="seconds"), "head": "", "story": "", "date_only": False, "tag": tag, "day": day}
    return f | ({"head": item.headline, "story": item.story[:240], "date_only": item.date_only} if item else {})


def _known(flagged: list[dict], pid: int, item: Item) -> bool:
    """Was this said about him before? A status: it is the last one told for that game, or older than the item that told it;
    anything else: the same story."""
    his = [f for f in flagged if f["who"] == pid]
    if item.tag and item.day:
        last = next((f for f in reversed(his) if f.get("tag") and f.get("day") == item.day), None)
        if last is not None:
            return last["tag"] == item.tag or bool(last["head"] and datetime.fromisoformat(last["at"]) > item.at)
        his = [f for f in his if not f.get("day")]          # another game's status is another story
    mine = {"published": item.published, "date_only": item.date_only, "headline": item.headline, "summary": item.story}
    return any(f["head"] and same_story({"published": datetime.fromisoformat(f["at"]), "date_only": f.get("date_only", False),
                                         "headline": f["head"], "summary": f.get("story", "")}, mine) for f in his)


def _tag_known(flagged: list[dict], change: dict, day: str) -> bool:
    """A change of ESPN's own tag that the news we told already covers: as bad for the next game, or cleared."""
    if change["kind"] != "status":
        return False
    last = next((f for f in reversed(flagged) if f["who"] == change["pid"] and f.get("tag") and (f.get("day") or day) >= day), None)
    if last is None:
        return False
    return severity(last["tag"]) >= severity(change["new"]) > 0 or (last["tag"] == "AVAILABLE" and change["new"] == "ACTIVE")


def remember(statuses: list[tuple[int, str, str | None]], now: datetime, cache_dir: Path = CACHE, items=()) -> None:
    """What a post has just said, so that the alerts don't repeat it: (player, status, game day) and the news items shown,
    (player, Item)."""
    state = nd._load(cache_dir, nd.STATE_FILE, {})
    if (mine := state.get("alerts")) is None:
        return                      # the alerts' first run will be silent anyway
    mine["flagged"] = mine.get("flagged", []) + [_flag(pid, now, tag, day) for pid, tag, day in statuses] \
        + [_flag(pid, i.published, i.tag, i.day, i) for pid, i in items]
    nd._save(cache_dir, nd.STATE_FILE, state)


# ---------------- a run ----------------

def run(con, league, me, opp, fas: list[tuple[int, str]], now: datetime, channel: str, day: str, cache_dir: Path = CACHE,
        free=(), told=()) -> nd.NewsDigest:
    """What is new for `channel` ("report" | "alerts"). `day` = the game day being decided; `free` = the free agents' player
    objects (their status and NBA team); `told` = (player, status, game day) an alert of this same poll has just said."""
    watch = nd.watch_list(me, opp, fas)
    players = {p.playerId: p for t in (me, opp) if t is not None for p in t.roster} | {
        p.playerId: p for p in free if p.playerId in {w.pid for w in watch}}
    for w in watch:
        w.team = w.team or getattr(players.get(w.pid), "proTeam", None)
    bf.import_web_news(con, now, cache_dir / web_news.STORE_FILE)
    bf.dedupe_news(con, now - KEEP)

    states = nd._load(cache_dir, nd.STATE_FILE, {})
    state = states.get(channel, {})
    last = datetime.fromisoformat(state["last_run"]) if state.get("last_run") else None
    d = nd.NewsDigest(channel, last, seeded=last is None and channel == "alerts", groups={w.pid: w.group for w in watch})
    flagged = [f for f in state.get("flagged", []) if datetime.fromisoformat(f["at"]) >= now - KEEP]
    flagged += [_flag(pid, now, tag, for_day) for pid, tag, for_day in told]
    alerted = states.get("alerts", {}).get("flagged", []) if channel == "report" else []

    for w in watch:
        fresh = []
        for item, seen in _items(con, w.pid, now):
            if seen > (last or now - REACH):
                if item.label and (item.day or day) >= day and not _known(flagged, w.pid, item):
                    fresh.append(item)
                else:
                    d.quiet[w.group] = d.quiet.get(w.group, 0) + 1
        latest = {i.day: i.uid for i in fresh if i.tag}                     # of several statuses for a game, the last
        for i in fresh:
            if (i.tag and latest[i.day] != i.uid) or _known(flagged, w.pid, i):
                d.quiet[w.group] = d.quiet.get(w.group, 0) + 1
                continue
            flagged.append(_flag(w.pid, i.published, i.tag, i.day, i))
            d.entries.append(Entry(w, i, [i.label], said=_known(alerted, w.pid, i)))
    seen_teams = set(state.get("mismatch_seen", []))
    for w in watch:
        m = nd.feed_mismatch(w, web_news.items_for(w.name, now - timedelta(days=nd.MISMATCH_DAYS)), now)
        if m is not None and f"{w.pid}:{m.team}" not in seen_teams:
            seen_teams.add(f"{w.pid}:{m.team}")
            d.mismatches.append((w, m))
    if d.seeded:
        d.entries, d.quiet, d.mismatches = [], {}, []
    order = {g: i for i, g in enumerate(nd.GROUPS)}
    d.entries.sort(key=lambda e: (order[e.player.group], -e.item.at.timestamp()))

    teams = {p.playerId: (p.name, p.proTeam) for p in free if getattr(p, "proTeam", None)}
    changes, snap = nd.team_changes(nd.current_teams(league, teams), nd._load(cache_dir, nd.TEAMS_FILE, None), now)
    nd._save(cache_dir, nd.TEAMS_FILE, snap)
    statuses, status_snap = _statuses(con, watch, players, now, cache_dir)
    if channel == "report":         # everything noticed since the last report: what the alerts saw, they have posted
        cut = last or now - REACH
        changes, statuses = ([c for c in log if datetime.fromisoformat(c["at"]) > cut] for log in (snap["log"], status_snap["log"]))
    stamp = now.isoformat(timespec="seconds")
    d.changes = [{**c, "said": c["at"] != stamp} for c in changes if c["pid"] in d.groups]
    d.status = [{**c, "said": c["at"] != stamp or _tag_known(flagged, c, day)} for c in statuses if c["pid"] in d.groups]

    states[channel] = {"last_run": stamp, "flagged": flagged, "mismatch_seen": sorted(seen_teams)[-500:]}
    nd._save(cache_dir, nd.STATE_FILE, states)
    if web_news.ACTIVE is not None:
        d.unmatched = web_news.ACTIVE.match([n for n in league.player_map.values() if isinstance(n, str)])
        web_news.ACTIVE.save()
    d.errors = list(web_news.LAST_ERRORS)
    return d


def _items(con, pid: int, now: datetime) -> list[tuple[Item, datetime]]:
    """(item, when we first had it) of his stories of the last day, oldest first."""
    out = []
    for r in con.execute(
            "SELECT n.uid, n.source, n.published, n.date_only, n.headline, n.summary, n.first_seen, (SELECT GROUP_CONCAT(DISTINCT "
            "d.source) FROM news d WHERE d.dup_of = n.uid AND d.source != n.source) FROM news n WHERE n.player_id = ? AND "
            "n.dup_of IS NULL AND n.published >= ? AND n.headline IS NOT NULL", (pid, (now - REACH).date().isoformat())):
        uid, source, published, date_only, headline, summary, seen, also = r
        published = datetime.fromisoformat(published)
        seen = datetime.fromisoformat(seen) if seen else published
        at = seen if date_only else published
        if at < now - REACH:
            continue
        said = read(about_him(source, headline, summary or ""), published) or Reading("")
        out.append((Item(uid, at, published, headline, summary or "", "+".join([source, *(also or "").split(",")]).rstrip("+"),
                         bool(date_only), said.label, said.tag, said.day), seen))
    return sorted(out, key=lambda x: x[0].at)


def _statuses(con, watch: list, players: dict, now: datetime, cache_dir: Path) -> tuple[list[dict], dict]:
    """Changes of ESPN's own tag and of the day each player is expected back: ESPN's date as last recorded, else the end of
    the absence the news states."""
    snap = con.execute("SELECT MAX(snap_id) FROM player_status").fetchone()[0]
    returns = NewsTags.load(con).returns(now) | {pid: ret[:10] for pid, ret in con.execute(
        "SELECT player_id, expected_return FROM player_status WHERE snap_id = ? AND expected_return IS NOT NULL", (snap,))}
    current = {w.pid: (w.name, getattr(p, "injuryStatus", None),
                       nd.next_game_day(p, date.fromisoformat(returns[w.pid])).isoformat() if w.pid in returns else None)
               for w in watch if (p := players.get(w.pid)) is not None}
    before = nd._load(cache_dir, nd.STATUS_FILE, None)
    changes, after = nd.status_changes(current, before, now)
    if before is not None and before.get("by") != "engine":         # the older digest read return days elsewhere: start over
        changes = [c for c in changes if c["kind"] == "status"]
        after["log"] = before.get("log", []) + changes
    after["by"] = "engine"
    nd._save(cache_dir, nd.STATUS_FILE, after)
    return changes, after


# ---------------- the alert ----------------

def alert_text(d: nd.NewsDigest) -> str | None:
    """The poll's Discord message: what is new about our players and the opponent's."""
    mine = ("ours", "opp")
    lines = [f"- {nd.change_text(c, d.groups)}" for c in d.changes if d.groups[c["pid"]] in mine and not c["said"]]
    lines += [f"- {nd.mismatch_text(w, i)}" for w, i in d.mismatches if w.group in mine]
    lines += [f"- {nd.status_text(c, d.groups)}" for c in d.status if d.groups[c["pid"]] in mine and not c["said"]]
    lines += [f"- {'OURS' if e.player.group == 'ours' else 'OPP'} {e.line()}" for e in d.entries if e.player.group in mine]
    return ("**News** (our players / opponent):\n" + "\n".join(lines)) if lines else None
