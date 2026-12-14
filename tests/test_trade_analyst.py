import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.league_watcher import PlayerValue, Trade, trade_flags  # noqa: E402
from agents.trade_analyst import (OUT_DELAY, Side, assess_completed, build_context,  # noqa: E402
                                  evaluate_trade, fairness, suggest, suggestable, to_proposal, trade_asset)
from agents.waiver_scout import Asset  # noqa: E402
from core.models import PlayerView  # noqa: E402

TIP = datetime(2026, 12, 10, 19)
ALL = {"PG", "SG", "SF", "PF", "C", "G", "F", "UT"}
DAYS = list(range(60, 80))       # rest of season: 20 days
WEEK = list(range(60, 66))


def a(name, fp, days=DAYS, status="ROSTER", pos=None, view=None):
    return Asset(name, set(pos) | {"UT"} if pos else ALL, fp, {p: TIP for p in days}, "BE", 0, status, view)


def view(name, injury="ACTIVE", gp=20, fpg=30.0):
    return PlayerView(name, "X", "C", ["C"], "BE", injury, gp, 30, fpg, fpg, fpg, fpg, fpg, 1.0, fpg)


def roster(prefix, fps, days=DAYS):
    return [a(f"{prefix}{i}", fp, days) for i, fp in enumerate(fps)]


def ctx_for(me, them, pool=(), cap=14, playoff=None):
    return build_context({"ME": me, "THEM": them}, list(pool), DAYS, WEEK, DAYS[0], playoff, cap=cap)


def test_fairness_refuses_lopsided_both_ways():
    assert fairness(1000, 950)[0]                  # 5%: fair
    ok, why = fairness(600, 1000)
    assert not ok and "against us" in why
    ok, why = fairness(1000, 600)
    assert not ok and "in our favour" in why       # refused even though it favours us
    assert fairness(50, 0)[0]                      # tiny absolute gap is noise


def test_lineup_gain_is_marginal_not_raw():
    # 10 starters at 40 play every day; a 30-FP/G player we get can't crack the lineup.
    me = roster("m", [40] * 10 + [10])
    them = roster("t", [30, 20])
    ctx = ctx_for(me, them)
    ev = evaluate_trade(ctx, "ME", "THEM", ["m10"], ["t0"])
    assert ev.me.ros_gain == 0                     # bench to bench, nothing gained
    me2 = roster("m", [40] * 9 + [10])             # 9 starters: the 10th slot is open
    ev2 = evaluate_trade(ctx_for(me2, them), "ME", "THEM", ["m9"], ["t0"])
    assert ev2.me.ros_gain == pytest.approx((30 - 10) * len(DAYS))


def test_two_for_one_open_spot_valued_at_replacement():
    fa = a("streamer", 12, status="FREEAGENT")
    # We have exactly 3 players and cap 3: giving 2 for 1 leaves an open spot, filled by the streamer.
    me = roster("m", [20, 20, 25])
    them = roster("t", [45, 5, 5])
    ctx = ctx_for(me, them, [fa], cap=3)
    ev = evaluate_trade(ctx, "ME", "THEM", ["m0", "m1"], ["t0"])
    assert ev.me.open_spots == 1
    # after: 25 + 45 + streamer 12 = 82 per day vs 65 before
    assert ev.me.ros_gain == pytest.approx((82 - 65) * len(DAYS))
    # They receive 2 for 1 at the cap: one of their 5s has to go.
    assert len(ev.them.drops) == 1 and ev.them.drops[0].startswith("t")


def test_out_player_valued_from_return_and_form_ignores_prior():
    v = view("hurt", injury="OUT", gp=20, fpg=30.0)
    v.fpg_proj = 60.0
    hurt = a("hurt", 0.0, view=v)
    ta = trade_asset(hurt, DAYS[0])
    assert ta.available_from == DAYS[0] + OUT_DELAY and 30 < ta.fp < 60
    assert trade_asset(hurt, DAYS[0], use_form=True).fp == 30.0
    assert not suggestable(hurt)
    assert not suggestable(a("rookie", 30, view=view("rookie", gp=2)))


def test_playoff_weight_and_calendar_days():
    me = roster("m", [10])
    ctx = build_context({"ME": me, "THEM": []}, [], DAYS, WEEK, DAYS[0], playoff_from_period=70)
    assert len(ctx.weights) == len(DAYS)           # every calendar day through the final counts
    assert ctx.raw(me[0]) == pytest.approx(10 * len(DAYS))


def test_suggest_finds_fair_consolidation_and_skips_lopsided():
    # Our depth for their star: 2-for-1 consolidation helps us (better starter, open spot), and their thin
    # roster (8 players, gaps filled at replacement) is better with two 30s than one 50.
    fa = a("fa", 8, status="FREEAGENT")
    me = roster("m", [30] * 9 + [22, 22, 21])
    them = roster("t", [50] + [20] * 7)
    ctx = ctx_for(me, them, [fa])
    got = suggest(ctx, "ME", form_ctx=ctx, budget=500)
    assert got, "expected at least one fair idea"
    for ev in got:
        assert ev.fair and ev.me.ros_gain >= 40 and ev.form.ros_gain >= 40
    # A one-sided star-for-scrub never appears.
    assert not any(ev.me.gives == ["m11"] and ev.me.gets == ["t0"] for ev in got)


def test_trade_proposal_id_is_date_scoped():
    me, them = roster("m", [30, 20]), roster("t", [25])
    ev = evaluate_trade(ctx_for(me, them), "ME", "THEM", ["m1"], ["t0"])
    w1 = NS(target_period=50, closes_at=datetime(2026, 12, 8, 19))
    w2 = NS(target_period=51, closes_at=datetime(2026, 12, 9, 19))
    p1, p2 = to_proposal(ev, {}, w1, []), to_proposal(ev, {}, w2, [])
    assert p1.kind == "trade" and p1.id != p2.id and p1.move["period"] == 50
    assert p1.move["give"] == ["m1"] and p1.move["get"] == ["t0"] and p1.move["with"] == "THEM"


def test_trade_approval_needs_its_own_confirmation(tmp_path):
    from agents.orchestrator import TradeNeedsConfirm, read_decisions, record_decision
    me, them = roster("m", [30, 20]), roster("t", [25])
    ev = evaluate_trade(ctx_for(me, them), "ME", "THEM", ["m1"], ["t0"])
    p = to_proposal(ev, {}, NS(target_period=50, closes_at=datetime(2026, 12, 8, 19)), [])
    (tmp_path / "2026-12-08.proposals.json").write_text(json.dumps({"proposals": [p.to_dict()]}), encoding="utf-8")
    with pytest.raises(TradeNeedsConfirm):
        record_decision(p.id, "approve", "", tmp_path)
    assert read_decisions(tmp_path) == []
    record_decision(p.id, "reject", "no", tmp_path)                       # rejecting needs no extra step
    e = record_decision(p.id, "approve", "", tmp_path, confirm_trade=True)
    assert e["trade_confirmed"] is True


def test_assess_completed_rebuilds_pre_trade_rosters():
    # Post-trade: ME has the star (t0), THEM has our two (m0, m1).
    me = roster("m", [30] * 9) + [a("star", 50)]
    them = [a("m0", 20), a("m1", 20)] + roster("t", [25] * 8)
    for x in me[:2]:
        x.name = f"x{x.name}"
    ctx = ctx_for(me, them)
    tr = Trade(datetime(2026, 12, 7), [("THEM", "ME", "star"), ("ME", "THEM", "m0"), ("ME", "THEM", "m1")])
    sides = assess_completed(ctx, tr)
    assert set(sides) == {"ME", "THEM"}
    assert sides["ME"].gets == ["star"] and sides["THEM"].gets == ["m0", "m1"]
    assert sides["ME"].ros_gain > 0
    tr2 = Trade(datetime(2026, 12, 7), [("THEM", "ME", "nobody")])
    assert assess_completed(ctx, tr2) is None      # dropped since: watcher falls back to raw values


def test_trade_flags_use_vor_when_sides_given():
    tr = Trade(datetime(2026, 12, 1), [("A", "B", "p1"), ("B", "A", "p2")])
    values = {"p1": PlayerValue(1000, 0, 30), "p2": PlayerValue(1000, 0, 30)}   # raw: even
    sides = {"A": Side("A", ["p1"], ["p2"], 600, 100, -300, 0), "B": Side("B", ["p2"], ["p1"], 100, 600, 250, 0)}
    raw = trade_flags(tr, values, [], [], {}, None, {})
    vor = trade_flags(tr, values, [], [], {}, None, {}, sides=sides)
    assert not any("value gap" in f for f in raw)
    gap = [f for f in vor if "value gap" in f]
    assert gap and "B gets 500 more VOR" in gap[0] and "lineup gain A -300, B +250" in gap[0]
