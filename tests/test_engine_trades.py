"""engine.trades on synthetic markets (no network, no real store)."""
from datetime import date, datetime, timedelta

import pytest

from engine import moves as mv
from engine import trades as td
from engine.availability import Avail
from engine.backtest import Pred
from engine.history import TeamGame
from engine.lineup import Outlook

WEEK = ["2026-12-14", "2026-12-15"]
LATER = [(date(2026, 12, 16) + timedelta(days=i)).isoformat() for i in range(20)]
SLOTS = ("PG", "C", "UT")
G, C, ANY = frozenset({"PG", "UT"}), frozenset({"C", "UT"}), frozenset({"PG", "C", "UT"})
US, THEM = 1, 2
NOW = datetime(2026, 12, 14, 10)
TIP = datetime(2026, 12, 14, 19)


def p(pid, elig=ANY, slot="BE", tag="ACTIVE", fpg=20.0, gp=20, **kw):
    return mv.Asset(pid, f"Player {pid}", elig, slot, "ROSTER", WEEK[0], tag, fpg=fpg, gp=gp, **kw)


def fa(pid, elig=ANY, fpg=10.0):
    return mv.Asset(pid, f"Free {pid}", elig, "FA", "FREEAGENT", WEEK[0], "ACTIVE", fpg=fpg, gp=20)


def market(ours, theirs, pool, fp, form=None, seen=None, cap=3, ir_slots=1, play=1.0, back=None):
    """fp: expected FP per game (every day a game). form: the same on actual season form (default: fp)."""
    back = back or {}

    def board(val):
        looks = {d: {pid: Outlook(pid, TeamGame(1, 2027, d, "", 1, 1, 2, True, False),
                                  Avail(0.0 if d < back.get(pid, "") else play, "test", True), Pred(v, 30.0), v * .5)
                     for pid, v in val.items()} for d in WEEK}
        return mv.Board(WEEK[0], list(WEEK), SLOTS, ours + theirs, pool, looks, dict(val),
                        {pid: len(LATER) for pid in val}, cap, ir_slots)
    dates = {pid: tuple(d for d in LATER if d >= back.get(pid, "")) for pid in fp}
    form = {**fp, **(form or {})}
    return td.Market(board(fp), board(form), {US: ours, THEM: theirs}, dates, {**form, **(seen or {})})


N = len(WEEK) + len(LATER)


def test_both_sides_are_valued_the_same_way():
    ours, theirs = [p(1), p(2), p(3)], [p(11), p(12), p(13)]
    m = market(ours, theirs, [fa(90)], {1: 30, 2: 20, 3: 15, 11: 28, 12: 22, 13: 14, 90: 10})
    a, b = td.evaluate(m, US, THEM, [2], [12]), td.evaluate(m, THEM, US, [12], [2])
    assert a.me.vor_in == pytest.approx((22 - 10) * N) and a.me.vor_out == pytest.approx((20 - 10) * N)
    assert (a.me.net, a.them.net) == (b.them.net, b.me.net) and a.me.net == pytest.approx(-a.them.net)
    assert a.me.week_gain == pytest.approx(b.them.week_gain) == pytest.approx(2 * len(WEEK))
    assert a.me.ros_gain == pytest.approx(b.them.ros_gain) == pytest.approx(2 * len(LATER))
    assert a.me.form_gain == pytest.approx(2 * N)


def test_value_counts_games_from_the_return_date():
    out = p(12, tag="OUT", slot="IR", expected_return=LATER[10])
    m = market([p(1)], [out], [fa(90)], {1: 20, 12: 30, 90: 10}, back={12: LATER[10]})
    assert m.vor(m.asset(12)) == pytest.approx((30 - 10) * 10)
    assert m.vor(m.asset(1)) == pytest.approx((20 - 10) * N)


def test_two_for_one_counts_the_cut_and_the_open_spot():
    # Cap 3 on both sides. We send 2 and 3 for 11: we fill the open spot at replacement (10), they must cut someone.
    ours, theirs = [p(1), p(2), p(3)], [p(11, fpg=40), p(12, fpg=12), p(13, fpg=11)]
    fp = {1: 30, 2: 26, 3: 25, 11: 40, 12: 12, 13: 11, 90: 10}
    m = market(ours, theirs, [fa(90)], fp)
    ev = td.evaluate(m, US, THEM, [2, 3], [11])
    assert ev.me.open_spots == 1 and ev.me.cuts == []
    assert ev.me.ros_gain == pytest.approx((30 + 40 + 10 - (30 + 26 + 25)) * len(LATER))
    assert [a.player_id for a in ev.them.cuts] == [13]              # lowest long-run value, never an incoming player
    assert ev.them.ros_gain == pytest.approx((26 + 25 + 12 - (40 + 12 + 11)) * len(LATER))
    # The cut is part of what they give up.
    assert ev.them.net == pytest.approx(((26 - 10) + (25 - 10) - (40 - 10) - (11 - 10)) * N)


def test_lopsided_trades_are_refused_both_ways_and_cuts_count():
    ours, theirs = [p(1), p(2), p(3)], [p(11), p(12), p(13)]
    fp = {1: 40, 2: 20, 3: 19, 11: 39, 12: 20, 13: 18, 90: 10}
    m = market(ours, theirs, [fa(90)], fp)
    assert td.evaluate(m, US, THEM, [1], [11]).fair
    bad, good = td.evaluate(m, US, THEM, [1], [12]), td.evaluate(m, US, THEM, [2], [11])
    assert not bad.fair and "against us" in bad.verdict
    assert not good.fair and "in our favour" in good.verdict        # refused even though it favours us
    # Even on the players exchanged, but the cut costs them more than the gap allows: refused.
    ours, theirs = [p(1), p(2), p(3)], [p(11, fpg=50), p(12, fpg=34), p(13, fpg=33)]
    m = market(ours, theirs, [fa(90)], {1: 40, 2: 30, 3: 30, 11: 50, 12: 34, 13: 33, 90: 10})
    ev = td.evaluate(m, US, THEM, [2, 3], [11])
    assert ev.me.net == pytest.approx(0) and not ev.fair and "cut" in ev.verdict


def test_incoming_injured_player_takes_an_open_ir_slot():
    out = p(12, tag="OUT", slot="IR", expected_return=LATER[5])
    ours, theirs = [p(1), p(2), p(3)], [p(11), out]
    m = market(ours, theirs, [fa(90)], {1: 30, 2: 20, 3: 20, 11: 20, 12: 30, 90: 10}, back={12: LATER[5]})
    ev = td.evaluate(m, US, THEM, [3], [11, 12])
    assert ev.me.cuts == [] and ev.me.open_spots == 0
    m = market(ours, theirs, [fa(90)], {1: 30, 2: 20, 3: 20, 11: 20, 12: 30, 90: 10}, back={12: LATER[5]},
               ir_slots=0)
    assert len(td.evaluate(m, US, THEM, [3], [11, 12]).me.cuts) == 1


def test_acceptance_reads_what_the_other_manager_sees():
    # Even on our model; on ESPN's page their 12 averages 28 and our 2 averages 20: they'd say no.
    ours, theirs = [p(1), p(2), p(3)], [p(11), p(12), p(13)]
    fp = {1: 30, 2: 24, 3: 15, 11: 35, 12: 24, 13: 15, 90: 10}
    even = td.evaluate(market(ours, theirs, [fa(90)], fp), US, THEM, [2], [12])
    seen = td.evaluate(market(ours, theirs, [fa(90)], fp, seen={2: 20, 12: 28}), US, THEM, [2], [12])
    assert even.fair and seen.fair
    assert even.accept.label != "unlikely" and seen.accept.label == "unlikely"
    assert seen.accept.index == pytest.approx(((20 - 10) - (28 - 10)) / 28)
    assert td.evaluate(market(ours, theirs, [fa(90)], fp, seen={2: 28, 12: 24}), US, THEM, [2], [12]
                       ).accept.label == "likely"


def test_asking_for_their_best_player_is_penalised_unless_they_get_a_better_one():
    ours, theirs = [p(1), p(2), p(3)], [p(11), p(12), p(13)]
    fp = {1: 31, 2: 30, 3: 15, 11: 30.5, 12: 20, 13: 15, 90: 10}
    m = market(ours, theirs, [fa(90)], fp)
    ask = td.evaluate(m, US, THEM, [2], [11]).accept
    assert ask.best_asked and ask.index == pytest.approx((30 - 30.5) / 30.5 - td.BEST_PENALTY)
    swap = td.evaluate(m, US, THEM, [1], [11]).accept
    assert not swap.best_asked and swap.index == pytest.approx(0.5 / 31)


def test_seen_value_leans_on_the_name_early_and_on_the_average_later():
    assert td.seen_value(20.0, 0, 40.0) == 40.0
    assert td.seen_value(20.0, td.NAME_GAMES, 40.0) == pytest.approx(30.0)
    assert 20.0 < td.seen_value(20.0, 60, 40.0) < 25.0
    assert td.seen_value(None, 0, 40.0) == 40.0 and td.seen_value(20.0, 5, None) == 20.0


def consolidation(form=None, seen=None, tag12="ACTIVE"):
    """Our spare centre for their spare guard: each side fills a hole it has, value even."""
    ours = [p(1, C, fpg=32), p(2, C, fpg=26), p(3, C, fpg=25)]
    theirs = [p(11, G, fpg=33), p(12, G, tag=tag12, fpg=25), p(13, G, fpg=24)]
    fp = {1: 32, 2: 26, 3: 25, 11: 33, 12: 25, 13: 24, 90: 12, 91: 12}
    return market(ours, theirs, [fa(90, G), fa(91, C)], fp, form, seen)


def test_suggest_finds_the_fair_swap_that_helps_both():
    got = td.suggest(consolidation(), US)
    assert got and all(e.fair and e.me.gain > 0 and e.me.form_gain > 0 and e.accept.label != "unlikely" for e in got)
    best = got[0]
    assert {a.player_id for a in best.me.gets} <= {12, 13} and best.them.gain > 0


def test_suggest_never_rests_on_projection_alone_or_on_a_no():
    assert td.suggest(consolidation(form={11: 1, 12: 1, 13: 1}), US) == []         # actual form disagrees
    assert td.suggest(consolidation(seen={11: 60, 12: 50, 13: 50}), US) == []       # they would never take it
    assert all(12 not in {a.player_id for a in e.me.gets} for e in td.suggest(consolidation(tag12="OUT"), US))


def test_suggestions_may_not_cost_the_other_lineup_on_either_measure():
    m = consolidation()
    assert td.suggest(m, US)
    real = td.evaluate

    def on_form_they_lose(*a):
        ev = real(*a)
        ev.them.form_gain = td.THEIR_MIN - 1
        return ev
    td.evaluate = on_form_they_lose
    try:
        assert td.suggest(m, US) == []
    finally:
        td.evaluate = real


def test_proposal_contract_and_deadline():
    m = consolidation()
    ev = td.suggest(m, US)[0]
    q = td.proposal(ev, "Team B", 56, TIP, deadline=None)
    assert q.kind == "trade" and q.closes_at == TIP and q.move["with"] == "Team B" and q.move["period"] == 56
    assert q.move["give_ids"] == [a.player_id for a in ev.me.gives] and q.move["closes_at"]
    assert q.week_fp == round(ev.me.week_gain, 1) and q.ros_fp == round(ev.me.ros_gain)
    assert ev.me.gives[0].name in q.give_up and q.why and "ESPN app" in q.how
    early = datetime(2026, 12, 14, 12)
    assert td.proposal(ev, "Team B", 56, TIP, deadline=early).closes_at == early
    assert td.closed(datetime(2027, 3, 1), early) and not td.closed(NOW, early) and not td.closed(NOW, None)


def test_news_lines_name_the_player_the_headline_leaves_out():
    m = market([p(1), p(2)], [p(11), p(12)], [fa(9)], {1: 30, 2: 20, 11: 30, 12: 20, 9: 5})
    ev = td.evaluate(m, 1, 2, [1], [11])
    plan = td.TradePlan(70, "", "", None, None, 1, {2: "Team B"}, m, [ev], [], {11: "2026-12-13 Won't return Sunday (ESPN)"}, "")
    (line,) = [c for c in plan.checks(ev) if c.startswith("[News]")]
    assert line == f"[News] {m.asset(11).name}: 2026-12-13 Won't return Sunday (ESPN)"


def test_a_hole_a_free_agent_fills_is_not_a_trade_gain():
    # They have no centre. Getting ours looks like +20 a day, but a free centre (12) is there for their worst guard.
    ours = [p(1, C, fpg=20), p(2, G, fpg=30), p(3, G, fpg=29)]
    theirs = [p(11, G, fpg=20), p(12, G, fpg=31), p(13, G, fpg=5)]
    fp = {1: 20, 2: 30, 3: 29, 11: 20, 12: 31, 13: 5, 90: 12, 91: 4}
    m = market(ours, theirs, [fa(90, C, fpg=12), fa(91, G, fpg=4)], fp)
    ev = td.evaluate(m, US, THEM, [1], [11])
    assert ev.them.ros_gain == pytest.approx(0)         # 31 + 20 + 12 either way (the free centre plays UT after it)


def test_an_injured_free_agent_is_not_what_they_see_on_the_wire():
    from dataclasses import replace
    hurt = replace(fa(91, fpg=31), tag="OUT", expected_return=LATER[9])
    m = market([p(1)], [p(11)], [fa(90), hurt], {1: 25, 11: 25, 90: 10, 91: 31})
    assert m.over_wire(m.asset(1)) == pytest.approx(25 - 10) and m.vor(m.asset(1)) == pytest.approx((25 - 10) * N)


def test_suggestions_leave_out_throw_ins():
    ours, theirs = [p(1), p(2), p(3)], [p(11), p(12), p(13)]
    m = market(ours, theirs, [fa(90)], {1: 30, 2: 20, 3: 11, 11: 28, 12: 22, 13: 14, 90: 10})
    assert td.suggestable(m, m.asset(2)) and not td.suggestable(m, m.asset(3))      # 1 FP a game over the wire


def test_acceptance_pairs_players_and_counts_only_extras_over_the_wire():
    ours, theirs = [p(1), p(2), p(3)], [p(11), p(12), p(13)]
    fp = {1: 30, 2: 24, 3: 8, 11: 35, 12: 26, 13: 9, 90: 20}
    m = market(ours, theirs, [fa(90)], fp)
    idx = lambda give, get: td.acceptance(m, THEM, [m.asset(x) for x in get], [m.asset(x) for x in give]).index
    # One for one: the averages they read, even when both sit near the free agents (8 for 26 is no offer).
    assert idx([3], [12]) == pytest.approx((8 - 26) / 26)
    # Two for one: the best two are compared, the extra player counts for what he adds over the wire (20), never less
    # than nothing (they can drop him).
    assert idx([1, 2], [12]) == pytest.approx((30 - 26 + (24 - 20)) / 30)
    assert idx([2, 3], [12]) == pytest.approx((24 - 26 + 0) / 26)
    assert idx([1], [12, 13]) == pytest.approx((30 - 26 - 0) / 30)


def test_the_forced_cut_is_the_player_the_lineup_misses_least():
    # Cap 3, slots PG, C, UT. The guard has the higher FP, but with another guard on the team only the centre fills C.
    ours = [p(1, fpg=30), p(2, elig=G, fpg=20), p(3, elig=C, fpg=15)]
    theirs = [p(11, elig=G, fpg=24), p(12, elig=G, fpg=22), p(13, fpg=14)]
    fp = {1: 30, 2: 20, 3: 15, 11: 24, 12: 22, 13: 14, 90: 5}
    m = market(ours, theirs, [fa(90, fpg=5)], fp)
    ev = td.evaluate(m, US, THEM, [1], [11, 12])
    assert [a.player_id for a in ev.me.cuts] == [2]
    # Nobody the lineup misses: the lowest value over the wire goes.
    m = market([p(1, fpg=30), p(2, fpg=16), p(3, fpg=15)], [p(11, fpg=29), p(12, fpg=28), p(13, fpg=27)],
               [fa(90, fpg=5)], {1: 30, 2: 16, 3: 15, 11: 29, 12: 28, 13: 27, 90: 5})
    roster, cuts, _ = m.settle(m.teams[US] + [m.asset(11), m.asset(12)], frozenset({11, 12}))
    assert [a.player_id for a in cuts] == [3, 2]


def test_a_cut_already_due_is_not_blamed_on_the_trade():
    # 4 is healthy on IR: one of us goes with or without the trade.
    ours = [p(1, fpg=30), p(2, fpg=14), p(3, fpg=13), p(4, slot="IR", fpg=30)]
    theirs = [p(11), p(12), p(13)]
    fp = {1: 30, 2: 14, 3: 13, 4: 30, 11: 28, 12: 15, 13: 14, 90: 12}
    m = market(ours, theirs, [fa(90, fpg=12)], fp)
    ev = td.evaluate(m, US, THEM, [3], [12])
    assert [a.player_id for a in ev.me.due] == [3] and [a.player_id for a in ev.me.cuts] == [2]
    text = " ".join(td.lines(ev, "Team B"))
    assert "with or without this trade" in text and "We must cut Player" not in text
    assert "the player the lineup misses least" in text     # an assumption for the numbers: the move planner names the drop
    q = td.proposal(ev, "Team B", 56, TIP)
    assert "instead of Player 3" in q.give_up


def test_fair_means_even_on_projection_and_on_actual_form():
    ours, theirs = [p(1), p(2), p(3)], [p(11), p(12), p(13)]
    fp = {1: 40, 2: 20, 3: 15, 11: 39, 12: 20, 13: 15, 90: 10}
    assert td.evaluate(market(ours, theirs, [fa(90)], fp), US, THEM, [1], [11]).fair
    ours_up = td.evaluate(market(ours, theirs, [fa(90)], fp, form={1: 30}), US, THEM, [1], [11])
    assert not ours_up.fair and "in our favour on actual season form" in ours_up.verdict
    theirs_up = td.evaluate(market(ours, theirs, [fa(90)], fp, form={11: 30}), US, THEM, [1], [11])
    assert not theirs_up.fair and "against us on actual season form" in theirs_up.verdict


def test_a_completed_trade_is_valued_from_the_rosters_before_it():
    from agents.league_watcher import Trade
    # 1 (30) went to THEM for 11 (12): both are already on their new rosters.
    m = market([p(11), p(2)], [p(1), p(12)], [fa(9)], {1: 30, 2: 20, 11: 12, 12: 8, 9: 5}, cap=2)
    tr = Trade(NOW, [("Us", "Them", "Player 1"), ("Them", "Us", "Player 11")])
    sides = td.completed(m, {US: "Us", THEM: "Them "}, tr)
    assert (sides["Us"].vor_gives, sides["Us"].vor_gets) == ((30 - 5) * N, (12 - 5) * N)
    assert sides["Us"].ros_gain == pytest.approx((12 - 30) * N) and sides["Them"].ros_gain == pytest.approx((30 - 12) * N)
    assert sides["Us"].week_gain == pytest.approx((12 - 30) * len(WEEK))
    gone = Trade(NOW, [("Us", "Them", "Player 77"), ("Them", "Us", "Player 11")])
    assert td.completed(m, {US: "Us", THEM: "Them"}, gone) is None      # dropped since: no value for him
