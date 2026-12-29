"""The alert poll on the engine (engine/alerts.py): dropped players, other teams' trades, and our starters' statuses."""
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

from agents import live_alerts as la
from agents import waiver_scout
from agents.league_watcher import Trade, Tx
from core import league_settings as ls
from engine import alerts, moves, official
from tests import fake_league as fl
from tests.fake_league import CENTER, TARGET, at, day, player
from tests.test_engine_report import PRE_LOCK as NOW
from tests.test_engine_report import good_pool, ours, world  # noqa: F401 - `world` is a fixture


@pytest.fixture
def wire(world, monkeypatch):  # noqa: F811
    """One player another team just dropped: `wire(status, clears, fp)` puts him on the wire and assesses him."""
    def drop(status="FREEAGENT", clears=None, fp=28, roster=None, used=0, **switches):
        him = player(21, "Cut Guard", 6, fp)
        world.build(roster, [him, *good_pool()[1:]], used=used)
        ls.activate(replace(ls.current(), engine_posts=True, official_report=True, absence_curve=True, **switches))
        monkeypatch.setattr(waiver_scout, "fetch_players_by_id", lambda lg, ids: [(him, status, clears)] if ids == [21] else [])
        tx = Tx(at(TARGET, "18:00"), "Team B", "DROPPED", "Cut Guard", player_id=21, team_id=20)
        return alerts.Live(world.league, world.league.teams[0], NOW).drop(tx)
    return drop


def test_a_dropped_player_who_beats_our_drop_says_act_now_with_the_runs_own_move(wire, world):  # noqa: F811
    a = wire()
    assert a.verdict == la.ACT_NOW and a.beats
    run = next(p for p in world.run().proposals if p.move.get("add") == "Cut Guard")
    assert (a.proposal.id, a.proposal.week_fp, a.proposal.ros_fp) == (run.id, run.week_fp, run.ros_fp)     # posts agree
    text = la.drop_text(a)
    assert text.startswith("**ACT NOW**: Team B dropped Cut Guard") and a.proposal.id in text
    assert f"{run.week_fp:+.1f} this week" in text and f"{run.ros_fp:+.0f} rest of season" in text and f"drop {run.move['drop']}" in text


def test_a_dropped_player_on_waivers_says_claim_early(wire):
    clears = at(TARGET + 1, "03:00")
    a = wire("WAIVERS", clears)
    assert a.verdict == la.CLAIM_EARLY and a.proposal.closes_at == clears and a.proposal.move["via"] == "waivers"
    assert a.waiver_rank == 1 and a.teams == 2 and "we're #1 of 2" in la.drop_text(a)


def test_a_dropped_player_we_should_leave_alone(wire):
    a = wire(fp=9)
    assert (a.verdict, a.proposal) == ("watch", None) and "Doesn't beat our drop" in la.drop_text(a)
    assert wire("ONTEAM").verdict == "gone"


def test_the_ir_lock_and_a_spent_budget_block_a_dropped_player(wire):
    back = [*ours()[:4], player(6, "Back Guard", 5, 28, "IR"), ours()[4]]
    a = wire(fp=45, roster=back)
    assert a.verdict == "BLOCKED" and a.proposal is None
    assert wire(used=7).verdict == "NO ACQUISITIONS"


def test_a_dropped_player_the_official_report_rules_out_says_so_at_the_same_value(wire, world):  # noqa: F811
    plain = wire()
    fl.official(world.con, at(TARGET, "18:00"), [(6, 21, "OUT")])
    world.con.commit()
    a = alerts.Live(world.league, world.league.teams[0], NOW).drop(Tx(NOW, "Team B", "DROPPED", "Cut Guard", player_id=21))
    assert a.proposal.week_fp == plain.proposal.week_fp and "official injury report" in la.drop_text(a)
    assert any("official injury report" in c for c in a.proposal.checks)


def test_a_trade_between_other_teams_is_valued_by_the_engine(world):  # noqa: F811
    world.build()
    ls.activate(replace(ls.current(), engine_posts=True))
    live = alerts.Live(world.league, world.league.teams[0], NOW)
    sides = live.assess(Trade(NOW, [("Team A", "Team B", "Rival Guard"), ("Team B", "Team A", "Star Guard")]))
    assert set(sides) == {"Team A", "Team B"} and sides["Team B"].vor_gets == sides["Team A"].vor_gives > 0


# ---------------- in the poll ----------------

@pytest.fixture
def polled(world, monkeypatch, tmp_path):  # noqa: F811
    """poll(txs) with the engine's switch on; what the older valuation would have said is `older`."""
    from agents import league_watcher as lw
    world.build()
    ls.activate(replace(ls.current(), engine_posts=True))
    monkeypatch.setattr(la, "assess_drop", lambda live, tx: la.DropAlert(tx.team, tx.player, "FREEAGENT", note="older"))

    def poll(*txs):
        monkeypatch.setattr(lw, "fetch_transactions", lambda league, size=50, **k: list(txs))
        la.save_seen([], NOW, tmp_path)
        return la.poll(world.league, world.league.teams[0], 2027, NOW, tmp_path, tmp_path / "reports", news=False)
    return poll


DROP = Tx(NOW, "Team B", "DROPPED", "Cut Guard", player_id=21, team_id=20, msg_id="m1")


def test_the_poll_uses_the_engine_for_drops_and_says_when_it_could_not(polled, monkeypatch):
    monkeypatch.setattr(alerts.Live, "drop", lambda self, tx: la.DropAlert(tx.team, tx.player, "FREEAGENT", note="engine"))
    assert "engine." in polled(DROP).messages[0]

    def boom(self, tx):
        raise KeyError("x")
    monkeypatch.setattr(alerts.Live, "drop", boom)
    (msg,) = polled(DROP).messages
    assert "older." in msg and "engine failed (KeyError)" in msg
    ls.activate(replace(ls.current(), engine_posts=False))
    assert "engine failed" not in polled(DROP).messages[0]


def test_the_poll_values_trades_with_the_engine(polled, monkeypatch):
    got = []
    monkeypatch.setattr(la, "assess_trades", lambda *a, assess=None: got.append(assess) or ["**Trade**: x"])
    out = polled(replace(DROP, action="TRADED", to="Team C", to_id=30))
    assert out.messages == ["**Trade**: x"] and got[0].__func__ is alerts.Live.assess

    def flaky(*a, assess=None):
        if assess is not None:
            raise KeyError("x")
        return ["**Trade**: older"]
    monkeypatch.setattr(la, "assess_trades", flaky)
    (msg,) = polled(replace(DROP, action="TRADED", to="Team C", to_id=30)).messages
    assert msg.startswith("**Trade**: older") and "engine failed (KeyError)" in msg


def test_a_player_dropped_after_the_last_tip_is_valued_on_tomorrows_roster(world, monkeypatch):  # noqa: F811
    him, spare = player(21, "Cut Guard", 6, 28), player(23, "Spare Guard", 6, 4)
    world.build(free=[him, spare, player(24, "Wire Guard", 6, 3)])
    monkeypatch.setattr(moves, "fetch_pool", lambda lg: fl.pool([him, player(24, "Wire Guard", 6, 3)]))   # Spare is ours now
    ls.activate(replace(ls.current(), engine_posts=True))
    mine = world.league.teams[0].roster
    world.league.espn_request.rosters = {TARGET + 1: {10: [*mine[:4], spare]}}            # Deep (5) is already gone
    monkeypatch.setattr(waiver_scout, "fetch_players_by_id", lambda lg, ids: [(him, "FREEAGENT", None)])
    a = alerts.Live(world.league, world.league.teams[0], at(TARGET + 1, "00:50")).drop(
        Tx(at(TARGET + 1, "00:45"), "Team B", "DROPPED", "Cut Guard", player_id=21, team_id=20))
    assert a.move.drop.name == "Spare Guard"


def test_after_the_first_tip_an_add_is_urgent_but_counts_from_the_next_game_day(world, monkeypatch):  # noqa: F811
    him, now = player(21, "Cut Guard", 6, 28), at(TARGET, "19:30")
    world.build(free=[him, *good_pool()[1:]])
    ls.activate(replace(ls.current(), engine_posts=True))
    monkeypatch.setattr(waiver_scout, "fetch_players_by_id", lambda lg, ids: [(him, "FREEAGENT", None)])
    a = alerts.Live(world.league, world.league.teams[0], now).drop(
        Tx(now, "Team B", "DROPPED", "Cut Guard", player_id=21, team_id=20))
    assert a.verdict == la.ACT_NOW
    assert (a.proposal.move["period"], a.proposal.closes_at) == (TARGET + 1, at(TARGET + 1, "19:00"))
    text = la.drop_text(a)
    assert "counts from Tue Nov 17" in text and "by Tue 19:00" in text


def test_before_the_first_tip_the_alert_gives_that_tip(wire):
    text = la.drop_text(wire())
    assert "by Mon 19:00" in text and "counts from" not in text


def test_the_older_valuation_uses_the_roster_window_too(world, monkeypatch):  # noqa: F811
    from agents import adjustments, lineup_optimizer
    world.build()
    monkeypatch.setattr(adjustments, "load_cached", lambda now: None)
    monkeypatch.setattr(waiver_scout, "fetch_pool", lambda lg: [])
    monkeypatch.setattr(waiver_scout, "roster_assets", lambda me, year: [])
    monkeypatch.setattr(lineup_optimizer, "healthy_on_ir", lambda me, year: [])
    live = la._Live(world.league, world.league.teams[0], 2027, at(TARGET, "19:30")).load()
    assert live.win.target_period == TARGET + 1 and live.periods[0] == TARGET + 1
