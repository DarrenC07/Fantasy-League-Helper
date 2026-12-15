"""News & injury monitor. Read-only.

Sources in code: ESPN's player news feed, plus RotoWire and NBC Sports (Rotoworld) web news once
agents/web_news.py is activated (daily run, alerts, player_check). The same story from several
sources is shown once, labelled with every source ("ESPN+NBC"). Yahoo Fantasy has no public news API
(OAuth app + league scope required), so Yahoo/beat-writer checks stay a web search at review time.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

FLAGS = {
    "injury": r"\b(out|questionable|doubtful|probable|game-time|injur\w*|sprain\w*|strain\w*|sore\w*|"
              r"back|ankle|knee|hamstring|calf|groin|wrist|illness|concussion|surgery|day-to-day|"
              r"week-to-week|sidelined|miss(es|ed)?|absence)\b",
    "role": r"(won't start|will start|starting lineup|start(s|ed)? in place|come off the bench|"
            r"off the bench|bench(ed)?|minutes restriction|limited minutes|rotation|demoted|promoted|"
            r"role|increased minutes|reduced minutes)",
    "roster": r"\b(trade[ds]?|waived|released|signed|g league|assigned|recalled|suspend\w*)\b",
}


@dataclass
class NewsItem:
    published: datetime
    headline: str
    story: str
    flags: set[str] = field(default_factory=set)
    source: str = "ESPN"
    date_only: bool = False          # RotoWire page items carry a date, not a time
    team: str | None = None          # the team the source lists him on (web sources)
    uid: str = ""
    seen_at: datetime | None = None  # web items: when our store first saw it

    def text(self, limit: int = 200) -> str:
        t = self.story if len(self.story) > len(self.headline) else self.headline
        return t[:limit]


STOPWORDS = set("a an the and or of to in on for at with from by is was will be his her he has had have "
                "after over during vs against game games night season this that it as".split())
STATUS_WORDS = ("out", "doubtful", "questionable", "probable", "available", "return", "traded", "waived",
                "signed", "start", "bench")
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOPWORDS and len(w) > 1}


def _signature(text: str) -> tuple:
    """(status words, weekdays named) e.g. ({'out'}, {'sunday'}): the gist of an availability note."""
    t = text.lower()
    return (frozenset(w for w in STATUS_WORDS if re.search(rf"\b{w}\b", t)),
            frozenset(d for d in WEEKDAYS if d in t))


def _numbers(text: str) -> set[str]:
    return set(re.findall(r"\b\d+(?:-\d+)?\b", re.sub(r"(\d+)-of-(\d+)", r"\1-\2", text)))


def same_story(a: NewsItem, b: NewsItem, hours: int = 18) -> bool:
    """Same player's same news from two sources: close in time AND (similar words, the same box-score
    numbers, or the same status + day). Sources word things differently, so no single test is enough.
    Headlines naming different statuses ("questionable" then "ruled out") are an update, never a copy."""
    if a.date_only or b.date_only:
        if abs((a.published.date() - b.published.date()).days) > 1:
            return False
    elif abs(a.published - b.published) > timedelta(hours=hours):
        return False
    ha, hb = _signature(a.headline)[0], _signature(b.headline)[0]
    if ha and hb and not (ha & hb):
        return False
    ta, tb = f"{a.headline} {a.story}", f"{b.headline} {b.story}"
    wa, wb = _words(ta), _words(tb)
    if wa and wb and len(wa & wb) / len(wa | wb) >= 0.3:
        return True
    shared = _numbers(ta) & _numbers(tb)
    if len(shared) >= 3 or (len(shared) >= 2 and any("-" in n for n in shared)):   # box-score lines
        return True
    sa, sb = _signature(ta), _signature(tb)
    return bool(sa[0] & sb[0]) and (bool(sa[1] & sb[1]) or not (sa[1] or sb[1]))


def dedupe(items: list[NewsItem]) -> list[NewsItem]:
    """Oldest report of each story wins; later copies only add their source name. Newest first."""
    out: list[NewsItem] = []
    for i in sorted(items, key=lambda x: (x.published, x.date_only)):
        dup = next((o for o in out if same_story(o, i)), None)
        if dup is None:
            out.append(i)
            continue
        for s in i.source.split("+"):
            if s not in dup.source.split("+"):
                dup.source += f"+{s}"
        dup.team = dup.team or i.team
        dup.flags |= i.flags
        if dup.date_only and not i.date_only:      # show the exact time when a copy has one
            dup.published, dup.date_only = i.published, False
    return sorted(out, key=lambda x: x.published, reverse=True)


def from_web(w) -> NewsItem:
    return NewsItem(w.published, w.headline, w.summary, tag(f"{w.headline} {w.summary}"), w.source, w.date_only,
                    w.team, w.uid, w.seen_at)


def _parse_time(s: str) -> datetime | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
    except (ValueError, AttributeError):
        return None


def tag(text: str) -> set[str]:
    return {name for name, rx in FLAGS.items() if re.search(rx, text, re.IGNORECASE)}


def mentions_early(name: str | None, headline: str, story: str) -> bool:
    """His last name in the headline or the story's first sentence. ESPN attaches slate previews and columns
    ("With the NBA Cup in the books, the regular season gets a little more regular...") to every player they
    mention; a real blurb about him names him right away. No name = keep (nothing to check against)."""
    from agents.web_news import norm_name
    words = norm_name(name or "").split()
    words = [w for w in words if w not in ("jr", "sr", "ii", "iii", "iv")]
    if not words:
        return True
    first = re.split(r"(?<=[.!?])\s+(?=[A-Z\"'])", (story or "").strip(), maxsplit=1)[0]
    text = set(norm_name(f"{headline} {first}").split())
    return words[-1] in text


def recent_news(player, days: int = 10, now: datetime | None = None, web: bool = True) -> list[NewsItem]:
    """News for a Player fetched with league.player_info(..., include_news=True), newest first,
    merged with RotoWire / NBC items for the same name (when web_news is active) and deduped.

    Skips video/highlight items (no information). Flags injury / role / roster keywords.
    """
    from agents import web_news
    now = now or datetime.now()
    out = []
    for n in player.news or []:
        when = _parse_time(n.get("published", ""))
        head = (n.get("headline") or "").strip()
        story = re.sub(r"<[^>]+>", "", n.get("story") or "").strip()
        if not when or now - when > timedelta(days=days):
            continue
        if re.search(r"highlights|video|recap$", head, re.IGNORECASE) and not story:
            continue
        name = getattr(player, "name", None)
        if not mentions_early(name, head, story):
            continue                     # a column or slate preview that only mentions him
        if not mentions_early(name, "", story):
            story = ""                   # a column named after him ("adds: Wendell Carter Jr., ..."): its body is
                                         # about the whole slate, so show and tag the headline only
        out.append(NewsItem(when, head, story, tag(head + " " + story), uid=f"espn:{n.get('id', '')}"))
    if web:
        out += [from_web(w) for w in web_news.items_for(getattr(player, "name", None), now - timedelta(days=days))]
    return dedupe(out)


def check_lines(player, year: int, stats_through: int, now: datetime, days: int = 10) -> list[str]:
    """Double-check lines for one player: game-log consistency under our scoring + flagged news.

    `player` must come from league.player_info(..., include_news=True) (per-game splits + news).
    Only games through `stats_through` count, so a half-finished night never skews the numbers.
    """
    from core.consistency import consistency, game_log

    log = [g for g in game_log(player, year) if g.period <= stats_through]
    c = consistency(log)
    out = []
    if c:
        out.append(f"{c.games} GP, {c.mean:.1f} FP/G (median {c.median:.1f}, typical {c.floor:.0f}-{c.ceiling:.0f}), "
                   f"last5 {c.last5:.1f}, {c.good_rate:.0%} games >=25, {c.bust_rate:.0%} <15 -> {c.label}; "
                   f"MIN last5 {c.min_last5:.0f} vs season {c.min_season:.0f}")
    news = [i for i in recent_news(player, days=days, now=now) if i.flags]
    for i in news[:2]:
        out.append(f"news {i.published:%b %d} {i.source} [{','.join(sorted(i.flags))}]: {i.text(200)}")
    if not news:
        out.append(f"news: nothing flagged in last {days} days")
    return out


def latest_injury_line(player, now: datetime, days: int = 14) -> str:
    """Newest injury-flagged item as one line (for the IR watch)."""
    news = [i for i in recent_news(player, days=days, now=now) if "injury" in i.flags]
    if not news:
        return f"no injury news in {days} days"
    i = news[0]
    return f"{i.published:%b %d} ({i.source}): {i.text(220)}"
