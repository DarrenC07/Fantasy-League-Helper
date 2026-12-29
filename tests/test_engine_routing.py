"""One switch (`engine_posts`) sends every full run to the engine or to the older agents, with the older run as the
fallback (agents/orchestrator.py), and the scripts post whichever came back."""
import json
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import alerts  # noqa: E402
import daily  # noqa: E402
import game_night  # noqa: E402

from agents import orchestrator as orch  # noqa: E402
from core import league_settings as ls  # noqa: E402
from core.proposal import Proposal  # noqa: E402
from core.run_schedule import PRE_LOCK, RECOMPUTE, PlannedRun, RunState  # noqa: E402
from engine import posts, report  # noqa: E402
from tests.fake_league import TARGET, at  # noqa: E402
from tests.test_engine_posts import ir_roster, line_with, star_pool, trade  # noqa: E402
from tests.test_engine_report import PRE_LOCK as NOW  # noqa: E402
from tests.test_engine_report import good_pool, world  # noqa: E402, F401 - `world` is a fixture


def old_report(now=NOW):
    """What the older agents return, as far as the summary, the signature and the file need it."""
    p = Proposal("add_drop", {"add": "x", "period": TARGET}, "ADD x", "why", 1.0, 0.0, "", at(TARGET, "19:00"))
    return orch.DailyReport(now, "Team A", NS(describe=lambda n: "window", phase="before_lock", target_period=TARGET), None, NS(opp=None), NS(
        worth=[1], used=0, limit=7, top_streams=[]), proposals=[p])


@pytest.fixture
def old(monkeypatch):
    calls = []
    monkeypatch.setattr(orch, "run_agents", lambda *a: calls.append(a) or old_report(a[3]))
    return calls


def test_off_means_the_older_agents_and_their_text(world, old, monkeypatch):  # noqa: F811
    world.build()
    ls.activate(replace(ls.current(), engine_posts=False, official_report=True, absence_curve=True))
    monkeypatch.setattr(report, "run", lambda *a, **k: pytest.fail("the engine ran with its switch off"))
    r = orch.run_daily(world.league, world.league.teams[0], 2027, NOW)
    assert len(old) == 1 and r.engine_error is None
    assert orch.post_text(r) == orch.summary_text(r) and orch.post_text(r, "HEAD") == "HEAD\n" + orch.summary_text(r)
    assert "engine" not in orch.summary_text(r)


def test_on_means_the_engine(world, old, tmp_path):  # noqa: F811
    world.build(ir_roster(), good_pool())
    ls.activate(replace(ls.current(), engine_posts=True))
    r = orch.run_daily(world.league, world.league.teams[0], 2027, NOW)
    assert posts.is_engine(r) and old == []
    assert orch.post_text(r, "HEAD") == posts.post_text(r, "HEAD") and orch.post_signature(r) == posts.signature(r)
    r.proposals.append(trade())
    path = orch.write_report(r, tmp_path)
    assert path.read_text(encoding="utf-8") == posts.render_markdown(r)
    side = json.loads((tmp_path / f"{path.stem}.proposals.json").read_text(encoding="utf-8"))
    assert set(side) == {"generated", "proposals"} and [p["id"] for p in side["proposals"]] == [p.id for p in r.proposals]
    assert orch.find_proposal(r.proposals[0].id, tmp_path).move == r.proposals[0].move          # decide.py


def test_an_engine_failure_sends_the_older_post_and_says_so(world, old, monkeypatch, tmp_path):  # noqa: F811
    world.build()
    ls.activate(replace(ls.current(), engine_posts=True))

    def boom(*a, **k):
        raise KeyError("x")
    monkeypatch.setattr(report, "run", boom)
    r = orch.run_daily(world.league, world.league.teams[0], 2027, NOW)
    assert len(old) == 1 and r.engine_error == "KeyError"
    first = orch.post_text(r).splitlines()[0]
    assert "engine failed" in first and "KeyError" in first and "older" in first


def test_an_expired_engine_proposal_is_never_sent(world, monkeypatch):  # noqa: F811
    world.build().rows = []
    gone = replace(trade(), closes_at=NOW - timedelta(minutes=1))
    monkeypatch.setattr(report.trading, "plan_live", lambda *a, **k: NS(proposals=lambda: [gone], notes=[]))
    assert gone not in world.run().proposals


# ---------------- the scripts ----------------

@pytest.fixture
def scripts(world, monkeypatch, tmp_path):  # noqa: F811
    """The scripts on the fake league: what they post goes to `sent`, state and reports to a temp folder."""
    w = NS(sent=[], world=world.build(ir_roster(), good_pool()), cache=tmp_path / "cache", reports=tmp_path / "reports")
    world.rows = [(3, "Third Guard", "OUT")]
    ls.activate(replace(ls.current(), engine_posts=True, official_report=True, absence_curve=True))
    lg = world.league
    state = NS(load=lambda: RunState.load(w.cache))
    monkeypatch.setattr(orch, "CACHE", w.cache)
    monkeypatch.setattr(orch, "REPORTS", w.reports)
    for mod in (daily, game_night, alerts):
        monkeypatch.setattr(mod, "send", lambda text, attach=None: w.sent.append((text, attach)) or (True, "sent"))
        monkeypatch.setattr(mod, "RunState", state, raising=False)
        monkeypatch.setattr(mod, "write_report", lambda r, d=w.reports: orch.write_report(r, d), raising=False)
        monkeypatch.setattr(mod, "record_full_run", lambda now: None, raising=False)
        monkeypatch.setattr(mod, "run_tracked", lambda league, me, year, now, *a, **k: orch.run_daily(league, me, year, now),
                            raising=False)
    monkeypatch.setattr(RunState, "save", _save_to(w.cache))
    w.session = {"league": lg, "me": lg.teams[0], "at": NOW}
    w.run = lambda kind, now: game_night.execute(NS(year=2027), PlannedRun(kind, now, now, TARGET, (at(TARGET, "19:00"),)),
                                                 now, w.session, True, False)
    return w


def _save_to(cache):
    real = RunState.save
    return lambda self, now, cache_dir=None: real(self, now, cache)


def test_a_recheck_is_posted_once_and_again_only_with_something_new(scripts):
    scripts.run(PRE_LOCK, NOW)
    assert len(scripts.sent) == 1 and scripts.sent[0][0].startswith("**Pre-lock re-check") and len(scripts.sent[0][0]) <= 2000
    scripts.run(PRE_LOCK, NOW + timedelta(minutes=10))
    assert len(scripts.sent) == 1                                       # same moves, same warnings
    scripts.world.rows = [(5, "Low Guard", "DOUBTFUL")]                 # Third is back, the drop is doubtful
    scripts.run(PRE_LOCK, NOW + timedelta(minutes=35))
    assert len(scripts.sent) == 2


def test_a_posted_id_stays_findable_after_a_quiet_recheck_with_a_later_deadline(scripts):
    scripts.run(PRE_LOCK, NOW)
    day = f"{NOW:%Y-%m-%d}"
    posted = json.loads((scripts.reports / f"{day}.proposals.json").read_text(encoding="utf-8"))["proposals"]
    scripts.run(PRE_LOCK, at(TARGET, "19:05"))                          # the first game has tipped: deadlines move on
    now_ = json.loads((scripts.reports / f"{day}.proposals.json").read_text(encoding="utf-8"))["proposals"]
    assert len(scripts.sent) == 1 and {p["id"] for p in now_} != {p["id"] for p in posted}
    for p in posted:
        if p["kind"] != "trade":
            assert orch.find_proposal(p["id"], scripts.reports).id == p["id"]


def test_tracked_moves_already_posted_do_not_make_the_next_recheck_news(scripts, monkeypatch):
    done = NS(entries=[{"decision": "taken", "id": "0123456789", "kind": "ir", "title": "ACTIVATE x", "at": None, "note": ""}],
              own_moves=[])
    plain = game_night.run_tracked
    monkeypatch.setattr(game_night, "run_tracked", lambda *a, **k: replace(plain(*a, **k), tracking=done))
    scripts.run(PRE_LOCK, NOW)
    scripts.run(PRE_LOCK, NOW + timedelta(minutes=5))
    assert len(scripts.sent) == 2                                       # a tracked move is always news
    monkeypatch.setattr(game_night, "run_tracked", plain)
    scripts.run(PRE_LOCK, NOW + timedelta(minutes=10))
    assert len(scripts.sent) == 2


def test_the_rerun_after_a_move_is_one_engine_post(scripts, monkeypatch):
    rep = NS(entries=[{"decision": "taken", "id": "0123456789", "kind": "ir", "title": "ACTIVATE x", "at": None, "note": ""}],
             own_moves=[], recompute_s=1.0, deferred=False, by=lambda d: [1] if d == "taken" else [])

    def tracked(league, me, year, now, **k):
        r = orch.run_daily(league, me, year, now)
        r.tracking = rep
        return rep, r
    monkeypatch.setattr(alerts, "track_and_recompute", tracked)
    RunState(last_call=TARGET).save(NOW)                                # the day's last call is out
    alerts.track(NS(year=2027), NOW, True, scripts.session, None)
    (text, _), = scripts.sent
    assert len(text) <= 2000 and text.count("ACTIVATE x") == 1 and "**Before the next tip" in text
    scripts.run(PRE_LOCK, NOW + timedelta(minutes=10))
    assert len(scripts.sent) == 1                                       # the re-check after it has nothing to add
    scripts.run(RECOMPUTE, NOW + timedelta(minutes=12))
    assert len(scripts.sent) == 2                                       # a re-run asked for is always posted


def test_the_older_posts_stay_as_they_were(scripts, old, monkeypatch):
    monkeypatch.setattr(game_night, "write_report", lambda r: Path("x.md"))
    ls.activate(replace(ls.current(), engine_posts=False))
    scripts.run(PRE_LOCK, NOW)
    run = PlannedRun(PRE_LOCK, NOW, NOW, TARGET, (at(TARGET, "19:00"),))
    assert scripts.sent == [(f"**{run.label}**\n{orch.summary_text(old_report())}", None)]


def test_the_daily_script_posts_the_engine_and_remembers_it(scripts, monkeypatch):
    monkeypatch.setattr(daily, "load_config", lambda: NS(year=2027))
    monkeypatch.setattr(daily, "get_league_retry", lambda cfg: scripts.session["league"])
    monkeypatch.setattr(daily, "get_my_team", lambda lg, cfg: scripts.session["me"])
    monkeypatch.setattr(daily, "datetime", NS(now=lambda: at(TARGET, "08:00")))
    monkeypatch.setattr(sys, "argv", ["daily.py"])
    assert daily.main() == 0
    (text, attach), = scripts.sent
    assert "early" in line_with(text, "Injury statuses") and attach == scripts.reports / "2026-11-16.md"
    assert RunState.load(scripts.cache).last_posted



# ---------------- the last call, then the lineup only ----------------

def with_star(scripts):
    """The scripts' league with a free agent worth adding."""
    on = ls.current()
    scripts.world.build(ir_roster(), star_pool())
    ls.activate(on)
    scripts.session.update(league=scripts.world.league, me=scripts.world.league.teams[0])


def test_the_first_recheck_is_posted_once_more_while_a_roster_move_is_open(scripts):
    r = orch.run_daily(scripts.world.league, scripts.session["me"], 2027, at(TARGET, "08:00"))
    orch.mark_posted(r, at(TARGET, "08:00"))                            # the morning post had the same moves
    scripts.world.rows = [(3, "Third Guard", "OUT")]
    quiet = orch.run_daily(scripts.world.league, scripts.session["me"], 2027, NOW)
    orch.mark_posted(quiet, NOW)
    scripts.run(PRE_LOCK, NOW)
    (text, _), = scripts.sent
    assert "**Last call**" in text and any(p.id in text for p in quiet.actions if p.kind != "lineup")
    scripts.run(PRE_LOCK, NOW + timedelta(minutes=10))
    assert len(scripts.sent) == 1                                       # once a day
    assert RunState.load(scripts.cache).last_call == TARGET


def test_no_last_call_without_an_open_roster_move_or_with_another_lock(scripts):
    from tests.test_engine_report import ours
    me = scripts.session["me"]

    def second_look():
        scripts.session["league"], scripts.session["me"] = scripts.world.league, scripts.world.league.teams[0]
        orch.mark_posted(orch.run_daily(scripts.world.league, scripts.world.league.teams[0], 2027, NOW), NOW)
        scripts.run(PRE_LOCK, NOW)
        return scripts.sent
    ls.activate(replace(ls.current(), roster_lock="INDIVIDUAL_GAME"))
    assert second_look() == [] and me is not None
    scripts.world.build(ours())
    ls.activate(replace(ls.current(), engine_posts=True, official_report=True, absence_curve=True))
    assert second_look() == []


def test_after_the_first_tip_a_recheck_only_speaks_up_about_the_lineup(scripts, monkeypatch):
    from engine import moves
    with_star(scripts)
    everyone = moves.fetch_pool
    monkeypatch.setattr(moves, "fetch_pool", lambda lg: everyone(lg)[1:])
    scripts.run(PRE_LOCK, NOW)
    assert "ADD " not in scripts.sent[0][0]
    monkeypatch.setattr(moves, "fetch_pool", everyone)                  # someone worth adding turns up, the lineup stands
    scripts.run(PRE_LOCK, at(TARGET, "20:15"))
    assert len(scripts.sent) == 1
    scripts.world.rows = [(3, "Third Guard", "AVAILABLE")]              # Third is back: the posted lineup is off
    scripts.run(PRE_LOCK, at(TARGET, "20:50"))
    text = scripts.sent[-1][0]
    assert len(scripts.sent) == 2 and "Nothing to do" in text and "ADD " not in text
    scripts.run(PRE_LOCK, at(TARGET, "20:55"))
    assert len(scripts.sent) == 2


def test_a_move_of_ours_found_by_a_late_recheck_gets_the_whole_post(scripts, monkeypatch):
    done = NS(entries=[{"decision": "taken", "id": "0123456789", "kind": "ir", "title": "ACTIVATE x", "at": None, "note": ""}],
              own_moves=[])
    plain = game_night.run_tracked
    with_star(scripts)
    scripts.run(PRE_LOCK, NOW)
    monkeypatch.setattr(game_night, "run_tracked", lambda *a, **k: replace(plain(*a, **k), tracking=done))
    scripts.run(PRE_LOCK, at(TARGET, "20:15"))
    text = scripts.sent[-1][0]
    assert len(scripts.sent) == 2 and "ACTIVATE x" in text and "ADD " in text


# ---------------- the older agents under the roster lock ----------------

def test_the_older_agents_plan_roster_moves_for_the_next_game_day_too(world, monkeypatch):  # noqa: F811
    from agents import (adjustments, ir_options, league_watcher, lineup_optimizer, live_alerts, news_digest, trade_analyst,
                        waiver_scout, web_news)
    seen = {}

    def note(name, out, at_=3):
        return lambda *a, **k: seen.__setitem__(name, a[at_].target_period) or out
    world.build()
    monkeypatch.setattr(web_news, "activate", lambda now: None)
    monkeypatch.setattr(waiver_scout, "fetch_pool", lambda lg: [])
    monkeypatch.setattr(adjustments, "activate", lambda *a, **k: None)
    monkeypatch.setattr(lineup_optimizer, "plan_lineup", note("lineup", NS(proposal=lambda c: None)))
    monkeypatch.setattr(waiver_scout, "run_scout", note("scout", NS(pool=[], proposals=[])))
    monkeypatch.setattr(ir_options, "run_ir", note("ir", NS(proposals=[])))
    monkeypatch.setattr(league_watcher, "week_projection", note("week", NS(matchup=3, opp=None)))
    monkeypatch.setattr(live_alerts, "save_week_totals", lambda *a: None)
    monkeypatch.setattr(news_digest, "top_free_agents", lambda s: [])
    monkeypatch.setattr(news_digest, "save_watch", lambda *a: None)
    monkeypatch.setattr(news_digest, "run_news", lambda *a, **k: None)
    monkeypatch.setattr(trade_analyst, "league_contexts", note("contexts", None, 2))
    monkeypatch.setattr(league_watcher, "run_watch", lambda *a, **k: NS(standings=[]))
    monkeypatch.setattr(trade_analyst, "run_trades", note("trades", NS(proposals=[])))
    r = orch.run_agents(world.league, world.league.teams[0], 2027, at(TARGET, "19:30"))
    assert seen == {"lineup": TARGET, "week": TARGET, "scout": TARGET + 1, "ir": TARGET + 1, "contexts": TARGET + 1, "trades": TARGET + 1}
    assert r.roster_win.rosters_locked and r.win.phase == "games_live"


# ---------------- a lineup the starter alert has posted ----------------

EVENING = at(TARGET, "20:15")           # rosters are locked, Third Guard tips at 21:00


@pytest.fixture
def ruled_out(scripts):
    """A re-check with nothing to post, then an alert: Third Guard is out, start Bench Guard."""
    from engine import starters
    scripts.world.build().rows = []
    scripts.session.update(league=scripts.world.league, me=scripts.world.league.teams[0])
    ls.activate(replace(ls.current(), engine_posts=True, official_report=True, absence_curve=True))
    scripts.run(PRE_LOCK, NOW)
    scripts.world.rows = [(3, "Third Guard", "OUT")]
    a = starters.check(scripts.world.league, scripts.world.league.teams[0], at(TARGET, "19:20"), scripts.cache)
    assert "Third Guard is OUT" in a.text and scripts.sent == []
    orch.mark_alerted(a, at(TARGET, "19:20"), scripts.cache)
    return scripts


def test_the_next_recheck_does_not_post_the_alerts_lineup_again(ruled_out):
    ruled_out.run(PRE_LOCK, EVENING)
    assert ruled_out.sent == []
    ruled_out.world.rows = [(3, "Third Guard", "OUT"), (5, "Bench Guard", "OUT")]       # another lineup is news
    ruled_out.run(PRE_LOCK, EVENING + timedelta(minutes=20))
    assert len(ruled_out.sent) == 1


def set_lineup(w, **slots):
    for p in w.world.league.teams[0].roster:
        p.lineupSlot = slots.get(p.name.split()[0], p.lineupSlot)


def test_a_lineup_i_have_set_is_no_news(ruled_out):
    set_lineup(ruled_out, Third="BE", Bench="UT")
    ruled_out.run(PRE_LOCK, EVENING)
    assert ruled_out.sent == []


def test_a_lineup_that_is_off_again_is_news(ruled_out):
    ruled_out.world.rows = [(3, "Third Guard", "AVAILABLE")]
    ruled_out.run(PRE_LOCK, EVENING)
    assert len(ruled_out.sent) == 1


def test_a_posted_lineup_i_have_set_is_no_news_before_the_first_tip_either(scripts):
    scripts.world.build().rows = [(3, "Third Guard", "OUT")]
    scripts.session.update(league=scripts.world.league, me=scripts.world.league.teams[0])
    ls.activate(replace(ls.current(), engine_posts=True, official_report=True, absence_curve=True))
    scripts.run(PRE_LOCK, NOW)
    set_lineup(scripts, Third="BE", Bench="UT")
    scripts.run(PRE_LOCK, NOW + timedelta(minutes=20))
    assert len(scripts.sent) == 1 and "Lineup" in scripts.sent[0][0]


def test_a_rerun_after_a_status_change_is_posted_only_with_something_new(ruled_out):
    def rerun(note):
        game_night.execute(NS(year=2027), PlannedRun(RECOMPUTE, EVENING, EVENING, TARGET, (EVENING,), note=note), EVENING,
                           ruled_out.session, True, False)
    rerun("Third Guard ACTIVE -> OUT")
    assert ruled_out.sent == []
    rerun("")                                                           # after a move of mine
    assert len(ruled_out.sent) == 1


def test_the_alert_script_remembers_what_it_posted(scripts, monkeypatch):
    from agents.live_alerts import PollResult
    from engine.starters import StarterAlert
    alert, got = StarterAlert("!! **Starter alert**"), []
    monkeypatch.setattr(alerts, "poll", lambda *a, **k: PollResult(messages=["!! **Starter alert**"], starter=alert))
    monkeypatch.setattr(alerts, "track", lambda *a, **k: None)
    monkeypatch.setattr(alerts, "mark_alerted", lambda a, now: got.append(a))
    quiet = NS(ready=lambda now: True, ok=lambda now: False, save=lambda: None)
    for notify in (False, True):
        alerts.run_once(NS(year=2027), quiet, notify, True, {"league": 1, "me": 1, "at": __import__("datetime").datetime.now()})
    assert got == [alert]
