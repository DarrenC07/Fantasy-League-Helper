"""The matchup score, the top-N race and the league watch of a run on the engine: no number comes from the older agents."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

from agents import adjustments, league_watcher, live_alerts as la, news_digest, orchestrator as orch, web_news
from agents.league_watcher import Trade, Tx
from core import league_settings as ls
from engine import alerts, posts, report
from tests import fake_league as fl
from tests.fake_league import TARGET, at, player
from tests.test_engine_report import MORNING, PRE_LOCK, world  # noqa: F401 - `world` is a fixture

REAL = {n: getattr(report, n) for n in ("matchup", "league_watch")}
DIGEST, OLDER = report.digest, report.older_sections
RIVAL_A, RIVAL_B = "Team B", "Team C"


@pytest.fixture
def full(world, monkeypatch, tmp_path):  # noqa: F811
    """`world` with the real matchup and league sections; the older projections must not be asked."""
    def old(*a, **k):
        raise AssertionError("an older agent's number")
    for n, f in REAL.items():
        monkeypatch.setattr(report, n, f)
    for mod, n in ((league_watcher, "week_projection"), (league_watcher, "player_values"),
                   (league_watcher, "unrostered_values"), (adjustments, "activate")):
        monkeypatch.setattr(mod, n, old)
    world.moves = []
    monkeypatch.setattr(league_watcher, "fetch_transactions", lambda league, size=50, types=None: [
        t for t in world.moves if types is None or t.action == "TRADED"])
    save = la.save_week_totals
    monkeypatch.setattr(la, "save_week_totals", lambda week, now, cache_dir=None, by=None: save(week, now, tmp_path, by))
    world.cache = tmp_path
    return world


def test_the_posts_matchup_line_is_the_engines(full):
    full.build()
    r = full.run(top_n_bonus=1)
    assert r.notes == [] and r.week.my_days[TARGET][0] == pytest.approx(r.lineup.best.ev)
    me, them = full.league.teams
    line = f"Matchup vs Team B: {r.week.total(me):.0f}-{r.week.total(them):.0f}; top-1 race #1 ({r.week.cutoff_gap:+.0f})."
    assert line in posts.post_text(r) and "Projected final" in posts.render_markdown(r)


def test_a_failed_projection_costs_only_its_own_lines(full, monkeypatch):
    def boom(*a, **k):
        raise KeyError("x")
    full.build()
    monkeypatch.setattr(report.week, "project", boom)
    r = full.run()
    assert r.week is None and r.watch is None and r.moves is not None
    assert r.notes == ["The matchup projection failed (KeyError)."]


def dropped_and_added(when):
    return [Tx(when, RIVAL_B, "FA ADDED", "Rival Guard", team_id=30),
            Tx(when - timedelta(hours=2), RIVAL_A, "DROPPED", "Rival Guard", team_id=20)]


def test_a_handoff_of_an_injured_star_is_flagged(full):
    """The older watch valued a player who is OUT at 0 FP per game, below its bar for a flag."""
    full.build()
    full.league.teams[1].roster[0].injuryStatus = "OUT"
    full.league.teams[1].roster[0].fp = 40
    full.moves = dropped_and_added(MORNING)
    full.con.execute("UPDATE player_games SET line = '{\"PTS\": 40}' WHERE player_id = 11")
    (flag,) = full.run().watch.flagged
    assert "Team B dropped Rival Guard" in flag and "Team C added him" in flag


def test_a_handoff_of_a_fringe_player_is_not(full):
    full.build()
    full.con.execute("UPDATE player_games SET line = '{\"PTS\": 12}' WHERE player_id = 11")
    full.moves = dropped_and_added(MORNING)
    assert full.run().watch.flagged == []


def test_a_trade_alert_compares_the_race_with_the_engines_own_totals(full):
    full.build()
    full.run(top_n_bonus=1)
    ls.activate(replace(ls.current(), top_n_bonus=1, engine_sections=True))
    trade = Trade(PRE_LOCK, [("Team A", "Team B", "Rival Guard"), ("Team B", "Team A", "Star Guard")])
    live = alerts.Live(full.league, full.league.teams[0], PRE_LOCK)

    def text(**k):
        (msg,) = la.assess_trades(full.league, full.league.teams[0], 2027, PRE_LOCK, [trade], full.cache, **k)
        return msg
    before = la.load_week_totals(3, full.cache, by="engine")["totals"]["Team A"]
    assert "Top-1 race: we were #1" in text(engine=live) and f"Team A: projected {before:.0f} -> {before:.0f} (+0)" in text(engine=live)
    # totals the older projection saved are no "before" for the engine's
    la.save_week_totals(live.race().projection, PRE_LOCK, full.cache)
    assert "no earlier projection saved to compare" in text(engine=live)


# ---------------- the news digest in posts and alerts ----------------

@pytest.fixture
def desk(full, monkeypatch, tmp_path):
    """`full` with the real digest on a temp cache; `desk.item(pid, clock, headline)` = an ESPN story of today."""
    from engine import digest
    monkeypatch.setattr(report, "digest", DIGEST)
    monkeypatch.setattr(news_digest, "save_watch", lambda *a, **k: None)
    monkeypatch.setattr(news_digest, "run_news", lambda *a, **k: pytest.fail("the older digest ran"))
    run, remember = digest.run, digest.remember
    monkeypatch.setattr(digest, "run", lambda *a, **k: run(*a[:8], tmp_path, **k))
    monkeypatch.setattr(web_news, "activate", lambda *a, **k: None)
    full.item = lambda pid, when, text: fl.headline(full.con, pid, when, text)

    def start():
        ls.activate(replace(ls.current(), engine_posts=True, engine_sections=True))
        digest.nd._save(tmp_path, digest.nd.STATE_FILE, {
            c: {"last_run": at(TARGET, "12:00").isoformat()} for c in ("report", "alerts")})
    full.start = start
    return full


def news_lines_of(r):
    return [x for x in posts.post_text(r).splitlines() if x.startswith("- News: ")]


def test_the_posts_news_is_the_engines_digest(desk):
    desk.build(free=[player(21, "Free Guard", 6, 12)])
    desk.start()
    desk.item(11, at(TARGET, "17:00"), "Guard (hip) has been ruled out for Monday's game.")
    desk.item(12, at(TARGET, "17:00"), "Center scored 20 points (8-15 FG) with Guard (hip) sidelined.")
    r = desk.run()
    assert news_lines_of(r) == ["- News: [OUT] **Rival Guard**: Guard (hip) has been ruled out for Monday's game. (ESPN, Mon Nov 16 17:00)"]
    assert "(1 other new item(s)" in posts.render_markdown(r)


def test_a_status_the_post_shows_is_not_repeated_as_news(desk):
    desk.build()
    desk.start()
    desk.league.espn_request.news = {}
    desk.item(3, at(TARGET, "17:00"), "Guard (hip) is questionable for Monday's game.")
    desk.item(1, at(TARGET, "17:00"), "Guard was traded to the Nuggets on Monday.")
    r = desk.run()
    text = posts.post_text(r)
    assert "Third Guard QUESTIONABLE (news)" in text and len(news_lines_of(r)) == 1 and "[trade] **Star Guard**" in text
    assert "[QUESTIONABLE] **Third Guard**" in posts.render_markdown(r)


def test_alerts_and_posts_tell_a_story_once_between_them(desk):
    desk.build()
    desk.start()
    me, cache = desk.league.teams[0], desk.cache
    desk.item(11, at(TARGET, "17:00"), "Guard (hip) has been ruled out for Monday's game.")
    msg, _ = la.poll_news(desk.league, me, at(TARGET, "17:05"), cache)
    assert "OPP [OUT] **Rival Guard**" in msg and la.poll_news(desk.league, me, at(TARGET, "17:10"), cache)[0] is None
    desk.item(12, at(TARGET, "17:20"), "Center (knee) is doubtful for Monday's game.")
    r = desk.run()
    assert len(news_lines_of(r)) == 1 and "Rival Center" in news_lines_of(r)[0] and "[OUT] **Rival Guard**" in posts.render_markdown(r)
    orch.mark_posted(r, PRE_LOCK, cache)
    assert la.poll_news(desk.league, me, at(TARGET, "18:20"), cache)[0] is None


def test_the_poll_falls_back_to_the_older_digest(desk, monkeypatch):
    from engine import digest

    def boom(*a, **k):
        raise KeyError("x")
    desk.build()
    ls.activate(replace(ls.current(), engine_posts=True, engine_sections=True))
    monkeypatch.setattr(digest, "run", boom)
    asked = []
    monkeypatch.setattr(news_digest, "run_news", lambda *a, **k: asked.append(1) or news_digest.NewsDigest("alerts", None))
    assert la.poll_news(desk.league, desk.league.teams[0], PRE_LOCK, desk.cache) == (None, None) and asked == [1]


def test_our_players_status_change_still_asks_for_a_rerun(desk):
    desk.build()
    desk.start()
    la.poll_news(desk.league, desk.league.teams[0], at(TARGET, "17:05"), desk.cache)
    desk.league.teams[0].roster[2].injuryStatus = "OUT"
    told = [(3, "OUT", "2026-11-16")]
    msg, why = la.poll_news(desk.league, desk.league.teams[0], at(TARGET, "17:10"), desk.cache, told=told)
    assert why == "Third Guard ACTIVE -> OUT" and "IR-eligible (an IR slot is open" in msg and "status ACTIVE" not in msg


# ---------------- the switch ----------------

def test_off_means_the_older_sections_and_the_same_moves(full, monkeypatch):
    monkeypatch.setattr(report, "older_sections", OLDER)
    monkeypatch.setattr(report, "matchup", lambda *a, **k: pytest.fail("the engine's projection ran with its switch off"))
    seen = []
    monkeypatch.setattr(adjustments, "activate", lambda *a, **k: seen.append("adjustments"))
    monkeypatch.setattr(league_watcher, "week_projection", lambda *a, **k: seen.append("week") or NS(
        matchup=3, me=full.league.teams[0], opp=None, ranked=[], cutoff_gap=None))
    monkeypatch.setattr(news_digest, "save_watch", lambda *a, **k: None)
    monkeypatch.setattr(news_digest, "run_news", lambda *a, **k: seen.append("news"))
    monkeypatch.setattr(league_watcher, "run_watch", lambda *a, **k: seen.append("watch") or NS(flagged=[]))
    full.build()
    r = full.run(engine_sections=False)
    assert seen == ["adjustments", "week", "news", "watch"] and r.notes == [] and r.week.matchup == 3
    assert la.load_week_totals(3, full.cache) is not None and la.load_week_totals(3, full.cache, by="engine") is None


def test_off_leaves_the_alerts_news_and_race_to_the_older_agents(desk, monkeypatch):
    desk.build()
    desk.start()
    ls.activate(replace(ls.current(), engine_sections=False))
    asked = []
    monkeypatch.setattr(news_digest, "run_news", lambda *a, **k: asked.append("news") or news_digest.NewsDigest("alerts", None))
    la.poll_news(desk.league, desk.league.teams[0], PRE_LOCK, desk.cache)
    monkeypatch.setattr(league_watcher, "week_projection", lambda *a, **k: asked.append("week") or alerts.Live(
        desk.league, desk.league.teams[0], PRE_LOCK).race().projection)
    monkeypatch.setattr(league_watcher, "player_values", lambda *a, **k: asked.append("values") or {})
    monkeypatch.setattr(league_watcher, "unrostered_values", lambda *a, **k: {})
    trade = Trade(PRE_LOCK, [("Team A", "Team B", "Rival Guard"), ("Team B", "Team A", "Star Guard")])
    live = alerts.Live(desk.league, desk.league.teams[0], PRE_LOCK)
    la.assess_trades(desk.league, desk.league.teams[0], 2027, PRE_LOCK, [trade], desk.cache, engine=live)
    assert asked == ["news", "week", "values"] and live._market is not None         # both sides are still the engine's
