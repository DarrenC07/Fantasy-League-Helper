"""The command-line tools on the engine: the numbers of the full run, and `--old` for the older agents."""
import json
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from agents import web_news
from core import league_settings as ls
from engine import move_replay as mr, report
from scripts import lineup, player_check, scout, trade
from tests import fake_league as fl
from tests.fake_league import TARGET, at
from tests.test_engine_report import PRE_LOCK, SWITCHES, good_pool, ours, world  # noqa: F401

TOOLS = (scout, lineup, trade, player_check)


@pytest.fixture
def tool(world, monkeypatch, capsys):  # noqa: F811
    """tool(module, *args, now) -> what the script prints on the fake league."""
    def run(module, *args, now=PRE_LOCK, **switches):
        ls.activate(replace(fl.SETTINGS, **{**SWITCHES, **switches}))
        monkeypatch.setattr(module, "load_config", lambda: NS(year=2027))
        monkeypatch.setattr(module, "get_league", lambda cfg: world.league)
        monkeypatch.setattr(module, "get_my_team", lambda lg, cfg: world.league.teams[0])
        monkeypatch.setattr(module, "clock", lambda: now)
        capsys.readouterr()
        assert module.main(list(args)) == 0
        return capsys.readouterr().out
    run.world = world
    return run


def test_scout_shows_the_moves_of_the_full_run(tool):
    tool.world.build(free=good_pool()).rows = [(6, "Free Guard", "DOUBTFUL")]
    r, out = tool.world.run(), tool(scout)
    moves = [p for p in r.proposals if p.kind in ("add_drop", "ir")]
    assert moves
    for p in moves:
        assert f"[{p.id}]" in out and p.title in out and p.why in out


def test_lineup_shows_the_lineup_of_the_full_run(tool):
    tool.world.build().rows = [(3, "Third Guard", "OUT")]
    r, out = tool.world.run(), tool(lineup)
    (p,) = [p for p in r.proposals if p.kind == "lineup"]
    assert p.id in out and f"{r.lineup.best.ev:.1f}" in out and "official report" in out


def test_lineup_projects_the_matchup_like_the_posts(tool, monkeypatch):
    tool.world.build()
    monkeypatch.setattr(report, "older_projection", lambda *a, **k: pytest.fail("the older projection ran"))
    assert "Matchup" in tool(lineup)
    asked = []
    monkeypatch.setattr(web_news, "activate", lambda now: asked.append("web news"))     # the adjustments read it, as in a run
    monkeypatch.setattr(report, "older_projection", lambda *a, **k: asked.append("projection"))
    monkeypatch.setattr(lineup, "week_lines", lambda wk: ["Matchup from the older agents"])
    assert "older agents" in tool(lineup, engine_sections=False) and asked == ["web news", "projection"]


def test_trade_judges_a_named_trade_on_the_runs_market(tool):
    tool.world.build()
    out = tool(trade, "--give", "Star Guard", "--get", "Rival Guard")
    assert "give Star Guard, get Rival Guard" in out and "Our lineup:" in out


def test_a_script_reads_the_next_days_rosters_while_games_are_on(tool, monkeypatch):
    from engine import live
    tool.world.build(free=good_pool())
    seen, rosters = [], live.rosters
    monkeypatch.setattr(live, "rosters", lambda *a: seen.append(1) or rosters(*a))
    for module in TOOLS:
        tool(module, now=at(TARGET, "20:15"))
    assert len(seen) == len(TOOLS)


def test_player_check_gives_the_outlook_and_the_candidates_of_the_run(tool):
    tool.world.build(free=good_pool()).rows = [(3, "Third Guard", "QUESTIONABLE")]
    r, out = tool.world.run(), tool(player_check, "--candidates", "1")
    best = r.moves.result.best_by_add[0]
    look = r.moves.board.outlooks[r.moves.day][best.add.player_id]
    line = next(x for x in out.splitlines() if x.startswith("Free Guard: "))
    assert f"{look.fp:.1f} FP if he plays" in line and f"P(plays) {look.p:.2f}" in line
    assert "candidate" in out
    third = next(x for x in out.splitlines() if x.startswith("Third Guard: "))
    assert "QUESTIONABLE (official report" in third and "adds and trades don't count it" in third
    names = [x.split(":")[0] for x in out.split("== Outlook")[1].splitlines()[1:] if "next game" in x or "no game" in x]
    assert names[0] == "Star Guard" and names[-1] == "Free Guard"           # in the table's order


def test_player_check_says_uncounted_only_when_it_is(tool):
    tool.world.build([*ours(), fl.player(6, "Hurt Guard", 1, 20, tag="OUT")]).rows = [(1, "Hurt Guard", "OUT")]
    line = next(x for x in tool(player_check).splitlines() if x.startswith("Hurt Guard: "))
    assert "P(plays) 0.0" in line and "OUT (official report)" in line and "count it" not in line


def test_player_check_takes_names_from_any_roster(tool):
    tool.world.build()
    out = tool(player_check, "Rival Guard", "Nobody Known")
    assert "Rival Guard: " in out and "Star Guard: " not in out


@pytest.mark.parametrize("module, older", [(scout, "run_scout"), (lineup, "plan_lineup"), (trade, "run_trades"),
                                           (player_check, "scout_moves")])
def test_old_runs_the_older_agent(tool, monkeypatch, module, older):
    class Ran(Exception):
        pass

    def ran(*a, **k):
        raise Ran
    tool.world.build()
    monkeypatch.setattr(module, older, ran)
    monkeypatch.setattr("agents.adjustments.activate", lambda *a, **k: NS(records={}))
    with pytest.raises(Ran):
        tool(module, "--old")
    tool(module)


def test_old_scout_picks_stop_at_the_switch_to_the_engine(tmp_path):
    for name, add in (("2026-12-27", 9), ("2026-12-28", 8), ("2027-01-02", 7)):
        (tmp_path / f"{name}.proposals.json").write_text(
            json.dumps([{"kind": "add_drop", "move": {"add_id": add, "drop_id": 1, "period": add}}]))
    days = {9: "2026-12-27", 8: "2026-12-28", 7: "2027-01-02"}
    assert mr.old_scout_picks(tmp_path, days) == {"2026-12-27": (9, 1)}
