"""The Discord text, the report file and the "anything new?" signature of an engine run (engine/posts.py)."""
import re
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from core.proposal import Proposal
from engine import posts, report
from tests.fake_league import CENTER, TARGET, at, player
from tests.test_engine_report import MORNING, PRE_LOCK, good_pool, ours, world  # noqa: F401 - `world` is a fixture

HEAD = "**Pre-lock re-check (tips 19:00 ET, 1 game(s))**"


def ir_roster():
    """Back is healthy on IR (the lock); Late is still OUT there. Third is ruled out tonight. Low is the cheapest drop."""
    return [player(1, "Star Guard", 1, 40, "PG"), player(2, "Big Center", 1, 30, "C", CENTER),
            player(3, "Third Guard", 3, 20, "UT"), player(4, "Low Guard", 5, 6), player(5, "Mid Guard", 3, 18),
            player(6, "Back Guard", 5, 28, "IR"), player(7, "Late Guard", 5, 25, "IR", tag="OUT", missed=3)]


def star_pool():
    """A free agent worth adding even after the IR move."""
    return [player(21, "Free Guard", 6, 45), *good_pool()[1:]]


def trade():
    return Proposal("trade", {"give": ["Star Guard"], "get": ["Rival Guard"], "give_ids": [1], "get_ids": [11]},
                    "TRADE Star for Rival", "why", 1.0, 2.0, "Star Guard", None)


def line_with(text, bit):
    return next(x for x in text.splitlines() if bit in x)


def test_the_post_goes_ir_lock_then_the_next_tip_then_the_rest(world):  # noqa: F811
    world.build(ir_roster(), good_pool()).rows = [(3, "Third Guard", "OUT")]
    r = world.run()
    text = posts.post_text(r, HEAD)
    assert text.startswith(HEAD) and len(text) <= 2000
    order = [text.index(x) for x in ("!! IR roster lock", "**Before the next tip (Mon 19:00)**", "**Then**", "Report: reports/")]
    assert order == sorted(order)
    assert "Back Guard" in line_with(text, "!! IR roster lock")
    ids = [re.findall(r"^- `([0-9a-f]{10})`", part, re.M) for part in (text[order[1]:order[2]], text[order[2]:])]
    tip = at(TARGET, "19:00")
    assert ids == [[p.id for p in r.actions if p.closes_at <= tip], [p.id for p in r.actions if p.closes_at > tip]]
    assert ids[0] and ids[1]                    # the IR move closes at 19:00; the lineup's players tip at 21:00


def test_a_move_says_what_why_points_give_up_deadline_and_id(world):  # noqa: F811
    world.build(ir_roster(), good_pool()).rows = [(3, "Third Guard", "OUT")]
    r = world.run()
    text = posts.post_text(r)
    fix = next(p for p in r.actions if p.kind == "ir")
    line = line_with(text, fix.id)
    for bit in ("Back Guard", "Low Guard", "Why:", f"{fix.week_fp:+.1f} this week", f"{fix.ros_fp:+.0f} rest of season",
                "We give up: Low Guard (6.0 FP/G)", "By Mon 19:00"):
        assert bit in line, bit
    lineup = line_with(text, r.actions[0].id)
    assert "bench Third Guard (OUT, official report)" in lineup and "rest of season unchanged" in lineup


def test_a_player_still_out_on_ir_gets_one_plan_and_no_id(world):  # noqa: F811
    world.build(ir_roster(), good_pool())
    r = world.run()
    late = [x for x in posts.post_text(r).splitlines() if "Late Guard" in x]
    assert len(late) == 1 and late[0].startswith("- When ESPN clears Late Guard") and "`" not in late[0]


def test_the_plan_for_a_player_out_on_ir_counts_him_as_cleared(world):  # noqa: F811
    roster = ir_roster()[:5] + [player(7, "Late Guard", 5, 35, "IR", tag="OUT", missed=3)]
    world.build(roster, good_pool())
    r = world.run()
    (m,) = r.ir_plans
    looks = r.moves.board.outlooks[r.moves.day]
    assert looks[7].p == 0.0                                            # today's board: OUT
    # once cleared he plays as often as anyone who isn't hurt, and starts over Third every day
    assert m.activate.name == "Late Guard" and m.week_gain == pytest.approx(7 * looks[3].p * (looks[7].fp - looks[3].fp))


def test_a_plan_that_drops_the_same_player_as_a_proposed_move_says_which_one_holds(world):  # noqa: F811
    world.build(ir_roster(), [player(21, "Free Guard", 6, 45), *good_pool()[1:]])
    r = world.run()
    (m,) = r.ir_plans
    add = next(p for p in r.actions if p.move.get("add"))
    r.ir_plans = [replace(m, drop=replace(m.drop, name=add.move["drop"]))]
    assert f"if you don't make `{add.id}`" in line_with(posts.post_text(r), "When ESPN clears")
    r.ir_plans = [replace(m, drop=replace(m.drop, name="Someone Else"))]
    assert "if you don't make" not in posts.post_text(r)


def test_moves_that_drop_the_same_player_are_alternatives(world):  # noqa: F811
    world.build(free=star_pool())
    r = world.run()
    add = next(p for p in r.actions if p.move.get("add"))
    twin = replace(add, move={**add.move, "add": "Spare Guard", "add_id": 23}, title="ADD Spare Guard, DROP x")
    r.proposals.append(twin)
    text = posts.post_text(r)
    assert f"Instead of `{add.id}`" in line_with(text, f"`{twin.id}`") and "Instead of" not in line_with(text, f"- `{add.id}`")
    r.ir_plans = [NS(activate=NS(name="Late Guard", expected_return=None), to_ir=None, week_gain=1.0, ros_fp=0.0,
                     drop=NS(name=add.move["drop"], fpg=5.0))]
    assert f"if you make none of `{add.id}`, `{twin.id}`" in line_with(posts.post_text(r), "When ESPN clears")


def test_espns_own_tag_is_named_when_nothing_else_is_reported(world):  # noqa: F811
    roster = ours()
    roster[2].injuryStatus = roster[3].injuryStatus = "DAY_TO_DAY"
    world.build(roster).rows = [(3, "Third Guard", "AVAILABLE")]
    line = line_with(posts.post_text(world.run()), "Injury statuses")
    assert "Bench Guard DAY_TO_DAY (ESPN)" in line and "Third Guard" not in line          # the report has cleared Third


def test_a_name_ending_in_a_period_gets_no_second_one():
    assert posts.tidy("drop Derrick Jones Jr.. +26.5 this week") == "drop Derrick Jones Jr. +26.5 this week"
    assert posts.tidy("Report: more to come... and so on.") == "Report: more to come... and so on."


def test_posts_and_reports_are_tidied(world, monkeypatch):  # noqa: F811
    world.build(ir_roster(), good_pool())
    r = world.run()
    r.ir_plans = [replace(m, drop=replace(m.drop, name="Low Guard Jr.")) for m in r.ir_plans]
    assert "drop Low Guard Jr. " in posts.post_text(r) and "Jr.." not in posts.post_text(r) + posts.render_markdown(r)
    monkeypatch.setattr(posts, "tidy", lambda x: x)
    assert "Jr.." in posts.post_text(r) and "Jr.." in posts.render_markdown(r)          # what it is there for


def test_a_waiver_claim_behind_the_ir_lock_says_both(world, monkeypatch):  # noqa: F811
    from engine import moves
    from tests import fake_league as fl
    free = [player(21, "Free Guard", 6, 45), *good_pool()[1:]]
    world.build(ir_roster(), free)
    monkeypatch.setattr(moves, "fetch_pool", lambda lg: fl.pool(free, {21: at(TARGET, "18:30")}))
    r = world.run()
    add = next(p for p in r.actions if p.move.get("add") == "Free Guard")
    assert "After the IR move: waiver claim." in line_with(posts.post_text(r), add.id)


def test_an_equal_lineup_with_other_idle_players_is_not_news(world):  # noqa: F811
    roster = [player(1, "Star Guard", 1, 40, "PG"), player(2, "Big Center", 1, 30, "C", CENTER), player(3, "Third Guard", 3, 20, "UT"),
              player(4, "Bench Guard", 5, 15)]
    world.build(roster).rows = [(3, "Third Guard", "OUT")]
    r = world.run()
    p = r.proposals[0]
    idle = replace(p, move={**p.move, "changes": sorted(p.move["changes"] + [["Idle Guard", "PG", "BE"], ["Star Guard", "PG", "UT"]])})
    other = replace(r, proposals=[idle, *r.proposals[1:]])
    assert idle.id != p.id and posts.signature(other) == posts.signature(r)
    swap = replace(p, move={**p.move, "changes": [["Star Guard", "PG", "BE"], *p.move["changes"]]})
    assert posts.signature(replace(r, proposals=[swap, *r.proposals[1:]])) != posts.signature(r)


def test_trades_are_in_the_report_only(world):  # noqa: F811
    world.build()
    r = world.run()
    r.proposals.append(trade())
    assert "TRADE" not in posts.post_text(r) and not any(trade().id in x for x in posts.signature(r))
    md = posts.render_markdown(r)
    assert md.index("## Proposals") < md.index("## Trades: a fairness check") < md.index("TRADE Star for Rival")


def test_early_runs_say_so_and_name_the_next_check(world):  # noqa: F811
    world.build().rows = [(3, "Third Guard", "QUESTIONABLE")]
    early = line_with(posts.post_text(world.run(MORNING)), "Injury statuses")
    assert "early" in early and "18:15" in early and "Third Guard QUESTIONABLE (official report)" in early
    assert "early" not in line_with(posts.post_text(world.run(PRE_LOCK)), "Injury statuses")


def test_a_failed_source_and_an_uncounted_status_are_in_the_post(world):  # noqa: F811
    world.build(free=good_pool()).rows = [(6, "Free Guard", "DOUBTFUL")]
    r = world.run()
    add = next(p for p in r.actions if p.move.get("add") == "Free Guard")
    assert "DOUBTFUL" in line_with(posts.post_text(r), add.id)
    world.rows = None
    down = world.run(at(TARGET, "18:45"))
    assert any("official injury report" in x for x in posts.post_text(down).splitlines())


def news_entry(line, pid=1):
    return NS(line=lambda: line, said=False, player=NS(pid=pid), item=NS(tag=None, day=None))


def test_news_lines_name_the_player(world):  # noqa: F811
    world.build()
    r = world.run()
    entry = news_entry("[OUT] **Star Guard**: Won't return Sunday (RotoWire)")
    r.news = NS(changes=[], mismatches=[], status=[{"pid": 2, "kind": "status", "text": "Big Center: status ACTIVE -> OUT", "at": "2026-11-16T17:00"}],
                groups={1: "ours", 2: "ours"}, urgent=lambda: [entry])
    lines = [x for x in posts.post_text(r).splitlines() if x.startswith("- News")]
    assert len(lines) == 2 and "Star Guard" in lines[0] and "Big Center" in lines[1]


def test_a_flagged_trade_elsewhere_is_the_last_line_and_the_first_to_go(world):  # noqa: F811
    world.build()
    r = world.run()
    r.watch = NS(flagged=["Team B sends A; Team C sends B: value gap: " + "x" * 300, "other"])
    line = posts.post_text(r).splitlines()[-2]
    assert line.startswith("- League watch: 2 flag(s). Team B sends A") and len(line) < 260 and "more in the report" in line
    assert "League watch" not in posts.post_text(r, limit=len(posts.post_text(r)) - 150)


def test_a_long_post_is_cut_from_the_end_never_from_the_top(world):  # noqa: F811
    roster = [NS(**{**vars(p), "name": p.name + " von Langenname-Hohenstein"}) for p in ir_roster()]
    world.build(roster, good_pool()).rows = [(3, "Third Guard von Langenname-Hohenstein", "OUT")]
    r = world.run()
    r.notes = [f"Source {i} failed (ConnectionError)." for i in range(2)]
    r.news = NS(changes=[], mismatches=[], status=[], groups={},
                urgent=lambda: [news_entry("**Star Guard**: " + "x" * 260, i) for i in range(6)])
    r.actions[0].checks.append("y" * 100)
    text = posts.post_text(r, HEAD)
    assert len(text) <= 2000 and text.startswith(HEAD)
    for p in r.actions:
        assert p.id in text
    assert "Source 1 failed" in text and "Report: reports/" in text


def test_the_signature_changes_with_the_moves_not_with_the_clock(world):  # noqa: F811
    world.build(ir_roster(), good_pool()).rows = [(3, "Third Guard", "OUT")]
    r = world.run()
    sig = posts.signature(r)
    later = replace(r, proposals=[replace(p, move={**p.move, **({"closes_at": "2026-11-16T21:00"} if "closes_at" in p.move else {})},
                                          week_fp=1.0) for p in r.proposals])
    assert [p.id for p in later.proposals] != [p.id for p in r.proposals] and posts.signature(later) == sig
    world.rows = [(3, "Third Guard", "OUT"), (5, "Low Guard", "DOUBTFUL")]
    assert "reported:Low Guard:DOUBTFUL" in posts.signature(world.run(at(TARGET, "18:50")))     # he is the drop
    assert any("IR roster lock" in x for x in sig)


def test_an_older_report_is_rendered_by_the_older_code():
    assert posts.is_engine(object()) is False


def test_no_moves_says_so(world):  # noqa: F811
    world.build()
    text = posts.post_text(world.run())
    assert "Nothing to do" in text and "Adds: hold" in text


def test_report_lists_the_lineup_the_adds_and_the_sources(world):  # noqa: F811
    world.build(ir_roster(), good_pool()).rows = [(3, "Third Guard", "OUT")]
    r = world.run()
    md = posts.render_markdown(r)
    for bit in ("## Lineup", "## Adds considered", "## When ESPN clears", "## Injury sources", "official injury report: Mon 18:00",
                "decide.py"):
        assert bit in md, bit
    assert report.EngineReport is type(r) and posts.is_engine(r)


# ---------------- after the day's first tip rosters are locked ----------------

LATE = at(TARGET, "21:30")              # 19:00 and 21:00 have tipped, 22:30 is ahead


def test_nothing_about_the_roster_is_asked_before_the_next_tip_while_rosters_are_locked(world):  # noqa: F811
    world.build(ir_roster(), star_pool())
    r = world.run(LATE)
    text = posts.post_text(r)
    now_, later = text.split("**Before the next tip (Mon 22:30)**")[1].split("**Adds, drops and IR moves", 1)
    moves = [p for p in r.actions if p.kind in ("add_drop", "ir")]
    assert {p.kind for p in moves} == {"add_drop", "ir"}
    for p in moves:
        assert p.id not in now_ and "By Tue 19:00" in line_with(later, p.id)
    assert "count from Tue Nov 17" in later.splitlines()[0] and "22:30" not in later
    assert "Rosters locked at 19:00" in posts.render_markdown(r)


def test_a_claim_that_clears_before_the_next_tip_is_not_asked_before_it_either(world, monkeypatch):  # noqa: F811
    from engine import moves
    from tests import fake_league as fl
    free = [player(21, "Free Guard", 6, 45), *good_pool()[1:]]
    world.build(free=free)
    monkeypatch.setattr(moves, "fetch_pool", lambda lg: fl.pool(free, {21: at(TARGET, "22:00")}))
    r = world.run(LATE)
    add = next(p for p in r.actions if p.move.get("add") == "Free Guard")
    assert add.closes_at == at(TARGET, "22:00")
    text = posts.post_text(r)
    assert text.index("**Adds, drops and IR moves") < text.index(add.id)


def test_a_plan_for_the_next_matchup_says_so(world):  # noqa: F811
    from tests import fake_league as fl
    world.build(free=good_pool())
    world.league = fl.league(ours(), world.league.teams[1].roster, good_pool(), period=21, used=7)
    text = posts.post_text(world.run(at(21, "19:30")))
    assert "next matchup" in text and "0/7 used" in text and "none left" not in text


def test_the_last_call_says_what_locks_and_when(world):  # noqa: F811
    world.build(ir_roster(), good_pool())
    r = world.run()
    text = posts.post_text(r, HEAD, last_call=True)
    line = line_with(text, "**Last call**")
    assert "19:00" in line and "adds, drops and IR moves" in line and text.startswith(HEAD)
    assert "Last call" not in posts.post_text(r, HEAD)


def test_a_later_recheck_is_about_the_lineup_only(world):  # noqa: F811
    world.build(ir_roster(), star_pool()).rows = [(3, "Third Guard", "OUT")]
    r = world.run(at(TARGET, "20:15"))
    r.news = NS(changes=[], mismatches=[], status=[], groups={}, urgent=lambda: [news_entry("**Star Guard**: x")])
    text = posts.post_text(r, HEAD, lineup_only=True)
    assert r.actions[0].kind == "lineup" and r.actions[0].id in text and "Third Guard OUT (official report)" in text
    for p in r.actions[1:]:
        assert p.id not in text
    assert "News" not in text and "When ESPN clears" not in text and "count from Tue Nov 17" in text


def test_a_new_add_idea_is_no_news_after_the_first_tip_and_a_new_lineup_is(world):  # noqa: F811
    world.build(ir_roster(), star_pool()).rows = [(3, "Third Guard", "OUT")]
    r = world.run(at(TARGET, "20:15"))
    said = posts.signature(r)
    fewer = replace(r, proposals=[p for p in r.proposals if p.kind != "add_drop"])
    assert not posts.lineup_news(fewer, said, None) and posts.lineup_news(r, [x for x in said if not x.startswith("lineup:")], None)
    gone = replace(r, proposals=r.proposals[1:])                        # the posted lineup isn't proposed any more
    assert posts.lineup_news(gone, said, at(TARGET, "21:00"))           # ... and could still be set: say so
    assert not posts.lineup_news(gone, said, at(TARGET, "20:00")) and not posts.lineup_news(gone, said, None)
