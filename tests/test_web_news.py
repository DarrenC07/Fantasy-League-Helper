"""Web news feeds: parsers (synthetic snippets in each site's layout), the cached store, name matching."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents import web_news as W  # noqa: E402
from agents.news_monitor import NewsItem, dedupe, recent_news, same_story  # noqa: E402

RSS = """<?xml version="1.0"?><rss><channel><title>x</title>
<item><guid>nba900002</guid><title>Jane Doe: Ruled out Sunday</title>
<link>https://www.rotowire.com//basketball/player/jane-doe-1</link>
<description>Doe (ankle) is out for Sunday's game.

        Visit RotoWire.com for more analysis on this update.</description>
<pubDate>Sun, 13 Dec 2026 6:28:00 AM PST</pubDate></item>
<item><guid>nba900001</guid><title>No colon here</title><pubDate>Sun, 13 Dec 2026 6:00:00 AM PST</pubDate></item>
</channel></rss>"""

ROTO_PAGE = """<div class="news-update">
  <img class="news-update__logo" src="x.png" alt="PHI">
  <div class="news-update__playerhead"><a class="news-update__player-link" href="/p">Jane Doe</a><a target="_blank" class="news-update__headline" href="/basketball/headlines/jane-doe-news-ruled-out-900002">Ruled out Sunday</a></div>
  <div class="news-update__main"><div class="news-update__timestamp">December 13, 2026</div>
  <div class="news-update__news">Doe (ankle) is out for Sunday&#39;s game.</div></div>
</div><div class="news-update is-injured">
  <img class="news-update__logo" src="y.png" alt="GS">
  <div class="news-update__playerhead"><a class="news-update__player-link" href="/q">Jos&eacute; Roe Jr.</a><a target="_blank" class="news-update__headline" href="/basketball/headlines/jose-roe-news-scores-899990">Scores 20</a></div>
  <div class="news-update__main"><div class="news-update__timestamp">December 12, 2026</div>
  <div class="news-update__news">Roe had 20 points.</div></div>
</div>"""


def nbc_post(first, last, team, head, when, slug, analysis="Some analysis. More words here."):
    return f"""<div class="PlayerNewsPost" style="--teamColor: #000">
  <span class="PlayerNewsPost-firstName">{first}</span> <span class="PlayerNewsPost-lastName">{last}</span>
  <span class="PlayerNewsPost-team-abbr">{team}</span>
  <button data-share-url="https://www.nbcsports.com/fantasy/basketball/player-news/{slug}"></button>
  <h3 class="PlayerNewsPost-headline">{head}</h3>
  <div class="PlayerNewsPost-analysis">{analysis}<div class="PlayerNewsPost-author">- Writer</div></div>
  <div class="PlayerNewsPost-date" data-time-ago-full data-date="{when}"></div>
</div>"""


NBC = nbc_post("Jane", "Doe", "PHI", "Jane Doe (ankle) is out for Sunday&rsquo;s game.", "2026-12-13T14:36:34.031Z",
               "2026-12-13/jane-doe-out") + nbc_post("Al", "Moe", "BOS", "Al Moe was traded to Boston.",
                                                     "2026-12-13T12:00:00Z", "2026-12-13/al-moe-traded")


def local(y, mo, d, h, mi, off):
    return datetime(y, mo, d, h, mi, tzinfo=timezone(timedelta(hours=off))).astimezone().replace(tzinfo=None)


def test_norm_name_and_team():
    assert W.norm_name("Nikola Jokić") == "nikola jokic"
    assert W.norm_name("Jaren Jackson Jr.") == "jaren jackson"
    assert W.norm_name("Shai Gilgeous-Alexander") == "shai gilgeous alexander"
    assert W.norm_name("De'Aaron Fox") == "deaaron fox"
    assert W.norm_name("Gary Payton II") == "gary payton"
    assert [W.canon_team(t) for t in ("PHI", "phx", "GS", "NO", "BOS", None)] == ["PHL", "PHO", "GSW", "NOP", "BOS", None]


def test_short_keeps_first_sentences_only():
    s = W.short("One two three. " * 40)
    assert len(s) <= W.SUMMARY_CHARS and s.endswith(".")
    assert W.short("Out Sunday.\n Visit RotoWire.com for more analysis on this update.") == "Out Sunday."


def test_parse_rotowire_rss():
    items = W.parse_rotowire_rss(RSS)
    assert len(items) == 1                       # the colon-less title is skipped
    i = items[0]
    assert (i.uid, i.player, i.headline, i.source) == ("rotowire:900002", "Jane Doe", "Ruled out Sunday", "RotoWire")
    assert i.published == local(2026, 12, 13, 6, 28, -8)
    assert i.summary == "Doe (ankle) is out for Sunday's game." and not i.date_only
    assert ".com//" not in i.url


def test_parse_rotowire_page_and_merge_with_rss():
    page = W.parse_rotowire_page(ROTO_PAGE)
    assert [(i.player, i.team, i.date_only) for i in page] == [("Jane Doe", "PHL", True), ("José Roe Jr.", "GSW", True)]
    assert page[0].summary == "Doe (ankle) is out for Sunday's game."
    merged = W.merge_rotowire(W.parse_rotowire_rss(RSS), page)
    jane = next(i for i in merged if i.uid == "rotowire:900002")
    assert not jane.date_only and jane.published.hour != 0 and jane.team == "PHL"   # RSS time + page team
    assert len(merged) == 2


def test_parse_nbc_page():
    items = W.parse_nbc_page(NBC)
    assert [(i.player, i.team, i.source) for i in items] == [("Jane Doe", "PHL", "NBC"), ("Al Moe", "BOS", "NBC")]
    assert items[0].headline == "Jane Doe (ankle) is out for Sunday’s game."
    assert items[0].summary == "Some analysis. More words here." and "Writer" not in items[0].summary
    assert items[0].uid == "nbc:2026-12-13/jane-doe-out"
    assert items[0].published == datetime(2026, 12, 13, 14, 36, 34, 31000, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)


class FakeWeb:
    def __init__(self, pages=None, fail=False):
        self.calls, self.fail = [], fail
        self.pages = pages or {}

    def __call__(self, url):
        self.calls.append(url)
        if self.fail:
            raise ConnectionError("down")
        if "rss" in url:
            return RSS
        if "rotowire" in url:
            return ROTO_PAGE
        return self.pages.get(url, NBC)


def test_store_ttl_backoff_and_seen_at(tmp_path):
    now = datetime(2026, 12, 13, 10, 0)
    s = W.NewsStore(path=tmp_path / "a" / W.STORE_FILE)
    web = FakeWeb()
    assert s.refresh(now, web, sleep=lambda _: None) == []
    assert len(s.items) == 4 and all(i.seen_at == now for i in s.items.values())
    n = len(web.calls)
    s.refresh(now + timedelta(minutes=W.TTL_MINUTES - 1), web, sleep=lambda _: None)
    assert len(web.calls) == n                       # inside the TTL: no fetch
    later = now + timedelta(minutes=W.TTL_MINUTES)
    s.refresh(later, web, sleep=lambda _: None)
    assert len(web.calls) > n and all(i.seen_at == now for i in s.items.values())   # first sighting kept
    s.save()
    s2 = W.NewsStore.load(tmp_path / "a")
    assert s2.items.keys() == s.items.keys() and all(i.seen_at == now for i in s2.items.values())
    down = W.NewsStore(path=tmp_path / W.STORE_FILE)
    errs = down.refresh(now, FakeWeb(fail=True), sleep=lambda _: None)
    assert len(errs) == 2 and "ConnectionError" in errs[0]
    assert not down.sources["nbc"].due(now + timedelta(minutes=5))   # backing off
    down.save()
    assert W.NewsStore.load(tmp_path).sources["nbc"].failures == 1


def test_nbc_pages_only_until_known_items(tmp_path):
    now = datetime(2026, 12, 13, 18)
    older = nbc_post("Old", "Guy", "LAL", "Old Guy is questionable.", "2026-12-12T10:00:00Z", "2026-12-12/old")
    pages = {W.NBC_PAGE: NBC, f"{W.NBC_PAGE}?p=2": older, f"{W.NBC_PAGE}?p=3": ""}
    slept = []
    s = W.NewsStore()
    s.add(W.parse_nbc_page(nbc_post("Last", "Run", "LAL", "x", "2026-12-12T09:00:00Z", "2026-12-12/last")), now)
    s.sources["rotowire"] = W.SourceState(fetched=now.isoformat())   # not due
    s.refresh(now, FakeWeb(pages), sleep=slept.append)   # page 1 doesn't reach our newest item: page on
    assert "nbc:2026-12-12/old" in s.items and slept == [W.NBC_CRAWL_DELAY, W.NBC_CRAWL_DELAY]
    web = FakeWeb(pages)
    s.refresh(now + timedelta(minutes=W.TTL_MINUTES), web, sleep=slept.append)
    assert [u for u in web.calls if "nbcsports" in u] == [W.NBC_PAGE]   # page 1 reaches back far enough


def test_match_logs_unmatched_and_ambiguous():
    s = W.NewsStore()
    s.add(W.parse_nbc_page(NBC), datetime(2026, 12, 13, 10))
    assert s.match(["Jane Doe", "Bob Two"]) == ["Al Moe"]
    assert s.match(["Jane Doe", "Jane Doe", "Al Moe"]) == ["Jane Doe"]   # two league players: never guess
    assert s.match([12, "Jane Doe", "Al Moe"]) == []                     # player_map also maps ids -> names


def test_recent_news_merges_web_and_dedupes():
    now = datetime(2026, 12, 13, 20)
    s = W.NewsStore()
    s.add(W.merge_rotowire(W.parse_rotowire_rss(RSS), W.parse_rotowire_page(ROTO_PAGE)) + W.parse_nbc_page(NBC), now)
    player = SimpleNamespace(name="Jane Doe", news=[
        {"published": "2026-12-13T15:00:00Z", "headline": "Jane Doe out Sunday", "story": "Doe (ankle) is out."}])
    try:
        assert len(recent_news(player, days=3, now=now)) == 1      # inactive store: ESPN only
        W.ACTIVE = s
        items = recent_news(player, days=3, now=now)
        assert len(items) == 1 and set(items[0].source.split("+")) == {"ESPN", "RotoWire", "NBC"}
        assert "injury" in items[0].flags and items[0].team == "PHL"
        assert recent_news(player, days=3, now=now, web=False)[0].source == "ESPN"
    finally:
        W.deactivate()


def test_same_story_rules():
    t = datetime(2026, 12, 13, 9)
    a = NewsItem(t, "Scores 22 points Saturday", "Okongwu had 22 points (8-13 FG, 2-6 3Pt), five rebounds", source="RotoWire")
    b = NewsItem(t + timedelta(hours=8), "Onyeka Okongwu posts 22 points (8-of-13 FGs) in win", "Big night.",
                 source="NBC")
    assert same_story(a, b)
    q = NewsItem(t, "Doe questionable for Sunday", "Doe (ankle) is questionable for Sunday's game vs Boston.")
    o = NewsItem(t + timedelta(hours=6), "Doe ruled out for Sunday", "Doe (ankle) is out for Sunday's game vs Boston.")
    assert not same_story(q, o)                       # an update, not a copy
    far = NewsItem(t + timedelta(days=2), a.headline, a.story)
    assert not same_story(a, far)
    assert len(dedupe([q, o])) == 2 and len(dedupe([a, b])) == 1
