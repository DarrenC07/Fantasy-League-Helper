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
from tests.test_engine_posts import ir_roster, line_with, trade  # noqa: E402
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

