"""Web player news: RotoWire + NBC Sports (Rotoworld) next to ESPN's feed. Read-only.

Sources (checked live: no login needed, both robots.txt files allow it):
- RotoWire RSS  https://www.rotowire.com/rss/news.php?sport=NBA  -> works, but only the 5 newest items
  (a `count` parameter is ignored), with exact times.
- RotoWire page https://www.rotowire.com/basketball/news.php      -> the 25 newest items, date only.
  Both use the same item ids, so the RSS supplies the time when it still has the item.
- NBC Sports: no working RSS. /fantasy/basketball/player-news/rss 404s and the page's own
  player-news.atom link is an empty feed (last updated Oct 20 2026). The player-news PAGE works:
  10 items per page with ISO timestamps, ?p=2, ?p=3 for older ones. robots.txt asks for a 10 s crawl
  delay, so extra pages are fetched only when page 1 doesn't reach back to the last fetch.

Copyright: only the headline and a short summary (first sentences, <= SUMMARY_CHARS) are stored.
Nothing here fetches on import: `activate()` (daily run, alerts, player_check) loads the cache and
refreshes stale sources; until then `items_for()` returns nothing, so unit tests never see the cache.
"""
import html as htmllib
import json
import re
import time as _time
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.config import ROOT

CACHE = ROOT / "cache"
STORE_FILE = "web_news.json"
TTL_MINUTES = 10            # a 5-min alert poll refreshes every other run
KEEP_DAYS = 14
SUMMARY_CHARS = 240
NBC_MAX_PAGES = 3
NBC_CRAWL_DELAY = 10        # seconds, from nbcsports.com/robots.txt
BACKOFF_CAP_MIN = 120
UNMATCHED_KEEP = 100

ROTOWIRE_RSS = "https://www.rotowire.com/rss/news.php?sport=NBA"
ROTOWIRE_PAGE = "https://www.rotowire.com/basketball/news.php"
NBC_PAGE = "https://www.nbcsports.com/fantasy/basketball/player-news"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"

# Feed abbreviations -> ESPN's (espn_api.basketball.constant.PRO_TEAM_MAP).
TEAM_ALIASES = {"PHI": "PHL", "PHX": "PHO", "GS": "GSW", "NO": "NOP", "NOR": "NOP", "NY": "NYK", "SA": "SAS",
                "UTAH": "UTA", "UTH": "UTA", "WSH": "WAS", "BRK": "BKN", "BK": "BKN", "CHO": "CHA", "CHH": "CHA"}
SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
TZ_OFFSETS = {"PST": -8, "PDT": -7, "MST": -7, "MDT": -6, "CST": -6, "CDT": -5, "EST": -5, "EDT": -4, "GMT": 0, "UTC": 0}


def norm_name(name: str) -> str:
    """'Nikola Jokić' -> 'nikola jokic'; drops Jr./III, dots, apostrophes, hyphens."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[.'`]", "", s)
    words = [w for w in re.split(r"[^a-z0-9]+", s) if w]
    while len(words) > 2 and words[-1] in SUFFIXES:
        words.pop()
    return " ".join(words)


def canon_team(abbr: str | None) -> str | None:
    if not abbr:
        return None
    a = abbr.strip().upper()
    return TEAM_ALIASES.get(a, a) or None


def short(text: str, limit: int = SUMMARY_CHARS) -> str:
    """First sentences up to `limit` chars (summary only, never the full write-up)."""
    text = re.sub(r"\s+", " ", text or "").strip()
    text = re.sub(r"\s*Visit RotoWire\.com for more analysis on this update\.?", "", text)
    if len(text) <= limit:
        return text
    cut, out = re.split(r"(?<=[.!?])\s+", text), ""
    for s in cut:
        if len(out) + len(s) + 1 > limit:
            break
        out = f"{out} {s}".strip()
    return out or text[: limit - 3].rstrip() + "..."


def _local(dt: datetime) -> datetime:
    """Aware -> this machine's local naive time (ET here), the convention across the project."""
    return dt.astimezone().replace(tzinfo=None)


def _text(fragment: str) -> str:
    return htmllib.unescape(re.sub(r"<[^>]+>", " ", fragment or "")).replace("\xa0", " ").strip()


@dataclass
class WebItem:
    source: str                   # RotoWire | NBC
    uid: str                      # "rotowire:543366" / "nbc:<url slug>"
    player: str                   # display name as the feed writes it
    team: str | None              # ESPN-style abbreviation
    published: datetime           # local naive; date-only items are midnight with date_only=True
    headline: str
    summary: str
    url: str = ""
    date_only: bool = False
    seen_at: datetime | None = None   # when OUR store first saw it ("newer than the last run" uses this)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["published"] = self.published.isoformat(timespec="seconds")
        d["seen_at"] = self.seen_at.isoformat(timespec="seconds") if self.seen_at else None
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "WebItem":
        d = dict(d)
        d["published"] = datetime.fromisoformat(d["published"])
        d["seen_at"] = datetime.fromisoformat(d["seen_at"]) if d.get("seen_at") else None
        return cls(**d)


# ---------------- parsers (pure, unit-tested on saved snippets) ----------------

def _rss_time(s: str) -> datetime | None:
    """'Sun, 13 Dec 2026 6:28:00 AM PST' -> local naive."""
    m = re.match(r"\s*\w{3}, (\d{1,2} \w{3} \d{4} \d{1,2}:\d{2}:\d{2} [AP]M) (\w{3})", s or "")
    if not m or m.group(2) not in TZ_OFFSETS:
        return None
    dt = datetime.strptime(m.group(1), "%d %b %Y %I:%M:%S %p")
    return _local(dt.replace(tzinfo=timezone(timedelta(hours=TZ_OFFSETS[m.group(2)]))))


def parse_rotowire_rss(xml: str) -> list[WebItem]:
    out = []
    for block in re.findall(r"<item>(.*?)</item>", xml or "", re.S):
        def tag_(name):
            m = re.search(rf"<{name}>(.*?)</{name}>", block, re.S)
            return htmllib.unescape(m.group(1).strip()) if m else ""
        guid, title, when = tag_("guid"), tag_("title"), _rss_time(tag_("pubDate"))
        num = re.sub(r"\D", "", guid)
        if not num or ":" not in title or not when:
            continue
        player, _, head = title.partition(":")
        out.append(WebItem("RotoWire", f"rotowire:{num}", player.strip(), None, when, head.strip(),
                           short(tag_("description")), tag_("link").replace(".com//", ".com/")))
    return out


def parse_rotowire_page(page: str) -> list[WebItem]:
    out = []
    for block in re.split(r'<div class="news-update(?: [^"]*)?">', page or "")[1:]:
        name = re.search(r'news-update__player-link"[^>]*>(.*?)</a>', block, re.S)
        head = re.search(r'news-update__headline" href="([^"]*?(\d+))">(.*?)</a>', block, re.S)
        team = re.search(r'news-update__logo"[^>]*alt="([A-Z]{2,4})"', block)
        day = re.search(r'news-update__timestamp">([^<]+)<', block)
        news = re.search(r'news-update__news">(.*?)</div>', block, re.S)
        if not (name and head and day):
            continue
        try:
            when = datetime.strptime(day.group(1).strip(), "%B %d, %Y")
        except ValueError:
            continue
        out.append(WebItem("RotoWire", f"rotowire:{head.group(2)}", _text(name.group(1)),
                           canon_team(team.group(1) if team else None), when, _text(head.group(3)),
                           short(_text(news.group(1) if news else "")),
                           "https://www.rotowire.com" + head.group(1), date_only=True))
    return out


def merge_rotowire(rss: list[WebItem], page: list[WebItem]) -> list[WebItem]:
    """Page items (team, 25 deep) with the RSS's exact time where the RSS still has the id."""
    exact = {i.uid: i for i in rss}
    out = []
    for i in page:
        r = exact.pop(i.uid, None)
        if r:
            i.published, i.date_only = r.published, False
        out.append(i)
    return out + list(exact.values())


def parse_nbc_page(page: str) -> list[WebItem]:
    out = []
    for block in re.split(r'<div class="PlayerNewsPost"', page or "")[1:]:
        first = re.search(r'PlayerNewsPost-firstName">(.*?)</span>', block, re.S)
        last = re.search(r'PlayerNewsPost-lastName">(.*?)</span>', block, re.S)
        team = re.search(r'PlayerNewsPost-team-abbr">\s*([A-Z]{2,4})\s*<', block)
        head = re.search(r'PlayerNewsPost-headline">(.*?)</h3>', block, re.S)
        when = re.search(r'PlayerNewsPost-date"[^>]*data-date="([^"]+)"', block)
        url = re.search(r'data-share-url="([^"]+)"', block)
        ana = re.search(r'PlayerNewsPost-analysis">(.*?)(?:<div class="PlayerNewsPost-author"|</div>)', block, re.S)
        if not (first and last and head and when and url):
            continue
        try:
            published = _local(datetime.fromisoformat(when.group(1).replace("Z", "+00:00")))
        except ValueError:
            continue
        slug = url.group(1).rstrip("/").split("/player-news/")[-1]
        out.append(WebItem("NBC", f"nbc:{slug}", f"{_text(first.group(1))} {_text(last.group(1))}",
                           canon_team(team.group(1) if team else None), published, short(_text(head.group(1)), 300),
                           short(_text(ana.group(1) if ana else "")), url.group(1)))
    return out


# ---------------- fetching ----------------

def http_get(url: str) -> str:
    import requests
    r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
    r.raise_for_status()
    return r.content.decode("utf-8", "replace")


@dataclass
class SourceState:
    fetched: str | None = None     # last good fetch (iso)
    failures: int = 0
    next_at: str | None = None     # back-off: no fetch before this (iso)
    error: str | None = None       # last error TYPE only

    def due(self, now: datetime, ttl: int = TTL_MINUTES) -> bool:
        if self.next_at and now < datetime.fromisoformat(self.next_at):
            return False
        return not self.fetched or now - datetime.fromisoformat(self.fetched) >= timedelta(minutes=ttl)

    def fail(self, now: datetime, err: Exception) -> None:
        self.failures += 1
        self.error = type(err).__name__
        wait = min(BACKOFF_CAP_MIN, TTL_MINUTES * 2 ** self.failures)
        self.next_at = (now + timedelta(minutes=wait)).isoformat(timespec="seconds")

    def ok(self, now: datetime) -> None:
        self.fetched, self.failures, self.next_at, self.error = now.isoformat(timespec="seconds"), 0, None, None


@dataclass
class NewsStore:
    items: dict[str, WebItem] = field(default_factory=dict)
    sources: dict[str, SourceState] = field(default_factory=dict)
    unmatched: list[str] = field(default_factory=list)
    path: Path | None = None

    @classmethod
    def load(cls, cache_dir: Path = CACHE) -> "NewsStore":
        f = cache_dir / STORE_FILE
        s = cls(path=f)
        if f.exists():
            d = json.loads(f.read_text(encoding="utf-8"))
            s.items = {x["uid"]: WebItem.from_dict(x) for x in d.get("items", [])}
            s.sources = {k: SourceState(**v) for k, v in d.get("sources", {}).items()}
            s.unmatched = d.get("unmatched", [])
        return s

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({
            "items": [i.to_dict() for i in sorted(self.items.values(), key=lambda i: i.published)],
            "sources": {k: asdict(v) for k, v in self.sources.items()},
            "unmatched": self.unmatched[-UNMATCHED_KEEP:]}, indent=1), encoding="utf-8")

    def add(self, items: list[WebItem], now: datetime) -> int:
        new = 0
        for i in items:
            old = self.items.get(i.uid)
            if old:
                i.seen_at = old.seen_at
                if old.date_only is False and i.date_only:   # keep an exact time learned earlier
                    i.published, i.date_only = old.published, False
            else:
                i.seen_at, new = now, new + 1
            self.items[i.uid] = i
        cutoff = now - timedelta(days=KEEP_DAYS)
        self.items = {k: v for k, v in self.items.items() if v.published >= cutoff}
        return new

    def newest(self, source: str) -> datetime | None:
        ts = [i.published for i in self.items.values() if i.source == source and not i.date_only]
        return max(ts) if ts else None

    def refresh(self, now: datetime, get=http_get, sleep=_time.sleep) -> list[str]:
        """Fetch each source whose TTL ran out (and isn't backing off). Never raises: returns error lines."""
        errors = []
        st = self.sources.setdefault("rotowire", SourceState())
        if st.due(now):
            try:
                rss = parse_rotowire_rss(get(ROTOWIRE_RSS))
                page = parse_rotowire_page(get(ROTOWIRE_PAGE))
                if not page and not rss:
                    raise ValueError("no items parsed (layout changed?)")
                self.add(merge_rotowire(rss, page), now)
                st.ok(now)
            except Exception as e:  # noqa: BLE001 - network/layout: back off, report the type
                st.fail(now, e)
                errors.append(f"RotoWire news fetch failed ({st.error}); retry after {st.next_at[11:16]}")
        st = self.sources.setdefault("nbc", SourceState())
        if st.due(now):
            try:
                reach = self.newest("NBC")
                got = []
                for p in range(1, NBC_MAX_PAGES + 1):
                    if p > 1:
                        sleep(NBC_CRAWL_DELAY)
                    batch = parse_nbc_page(get(NBC_PAGE if p == 1 else f"{NBC_PAGE}?p={p}"))
                    if not batch:
                        if p == 1:
                            raise ValueError("no items parsed (layout changed?)")
                        break
                    got += batch
                    if reach is None or min(i.published for i in batch) <= reach:
                        break    # this page already overlaps what we have
                self.add(got, now)
                st.ok(now)
            except Exception as e:  # noqa: BLE001
                st.fail(now, e)
                errors.append(f"NBC news fetch failed ({st.error}); retry after {st.next_at[11:16]}")
        return errors

    def for_name(self, name: str) -> list[WebItem]:
        key = norm_name(name)
        return sorted((i for i in self.items.values() if norm_name(i.player) == key),
                      key=lambda i: i.published, reverse=True)

    def match(self, league_names) -> list[str]:
        """Feed names with no exact (normalized) league player, or two of them. Logged, never guessed."""
        counts: dict[str, int] = {}
        for n in league_names:
            if isinstance(n, str):
                k = norm_name(n)
                counts[k] = counts.get(k, 0) + 1
        bad = sorted({i.player for i in self.items.values() if counts.get(norm_name(i.player), 0) != 1})
        self.unmatched = bad
        return bad


# ---------------- the store the rest of the code reads ----------------

ACTIVE: NewsStore | None = None
LAST_ERRORS: list[str] = []


def activate(now: datetime, refresh: bool = True, cache_dir: Path = CACHE, get=http_get, sleep=_time.sleep) -> NewsStore:
    """Load cache/web_news.json, refresh stale sources, save, and make it what recent_news() merges."""
    global ACTIVE, LAST_ERRORS
    store = NewsStore.load(cache_dir)
    LAST_ERRORS = store.refresh(now, get, sleep) if refresh else []
    store.save()
    ACTIVE = store
    return store


def deactivate() -> None:
    global ACTIVE
    ACTIVE = None


def items_for(name: str | None, since: datetime | None = None) -> list[WebItem]:
    if ACTIVE is None or not name:
        return []
    return [i for i in ACTIVE.for_name(name) if since is None
            or (i.published.date() >= since.date() if i.date_only else i.published >= since)]
