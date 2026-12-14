import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.league_watcher import Tx, parse_topics  # noqa: E402
from agents.live_alerts import (ACT_NOW, BACKOFF_CAP, CLAIM_EARLY, POLL_SECONDS, Backoff, DropAlert,  # noqa: E402
                                append_alert_proposals, drop_text, in_active_hours, load_seen, race,
                                save_seen, split_new, top5_lines, value_drop, verdict)
from agents.waiver_scout import Asset, Replacement  # noqa: E402
from core.models import PlayerView  # noqa: E402
from core.proposal import Proposal  # noqa: E402

T0 = datetime(2026, 12, 8, 12)
ALL = {"PG", "SG", "SF", "PF", "C", "G", "F", "UT"}
TIP = datetime(2026, 12, 10, 19)


def tx(i, action="DROPPED", team="X", player="p", minutes=0):
    return Tx(T0 + timedelta(minutes=minutes), team, action, player, 0, player_id=i, msg_id=f"m{i}")


def test_active_hours_wrap_past_midnight():
    assert in_active_hours(datetime(2026, 12, 8, 7, 0))
    assert in_active_hours(datetime(2026, 12, 8, 23, 55))
    assert in_active_hours(datetime(2026, 12, 9, 0, 59))
    assert not in_active_hours(datetime(2026, 12, 9, 1, 0))
    assert not in_active_hours(datetime(2026, 12, 9, 6, 59))


def test_first_run_seeds_silently_then_only_new(tmp_path):
    assert load_seen(tmp_path) is None
    new, ids = split_new([tx(1), tx(2)], None)
    assert new == [] and ids == ["m1", "m2"]
    save_seen(ids, T0, tmp_path)
    new, ids = split_new([tx(1), tx(2), tx(3, minutes=5)], load_seen(tmp_path))
    assert [t.msg_id for t in new] == ["m3"] and ids == ["m1", "m2", "m3"]
    new, _ = split_new([tx(1), tx(2), tx(3)], ids)
    assert new == []


def test_parse_topics_keeps_ids():
    topic = {"id": "T9", "date": T0.timestamp() * 1000,
             "messages": [{"id": "M1", "messageTypeId": 239, "for": 1, "targetId": 11}]}
    t = parse_topics([topic], {1: "X"}, {11: "p1"})[0]
    assert (t.topic_id, t.msg_id, t.action, t.team_id) == ("T9", "M1", "DROPPED", 1)
    trade = {"id": "T10", "date": T0.timestamp() * 1000,
             "messages": [{"id": "M2", "messageTypeId": 244, "from": 1, "to": 2, "targetId": 11}]}
    t = parse_topics([trade], {1: "X", 2: "Y"}, {11: "p1"})[0]
    assert (t.team_id, t.to_id, t.to) == (1, 2, "Y")   # our own moves are filtered on these ids


def test_backoff_doubles_caps_and_warns_once():
    b = Backoff()
    assert b.delay() == POLL_SECONDS and b.ready(T0)
    assert b.fail(T0) is False                       # one blip: no warning yet
    assert b.delay() == 2 * POLL_SECONDS and not b.ready(T0 + timedelta(seconds=POLL_SECONDS))
    assert b.fail(T0 + timedelta(minutes=20)) is True     # outage: warn once
    for k in range(10):
        assert b.fail(T0 + timedelta(hours=k + 1)) is False
    assert b.delay() == BACKOFF_CAP
    assert b.ok(T0 + timedelta(hours=12)) is True    # recovery message once
    assert b.failures == 0 and b.ok(T0 + timedelta(hours=13)) is False


def test_min_gap_between_polls():
    b = Backoff()
    b.ok(T0)
    assert not b.ready(T0 + timedelta(seconds=30)) and b.ready(T0 + timedelta(seconds=300))


def test_backoff_state_round_trip(tmp_path):
    b = Backoff()
    b.fail(T0)
    b.save(tmp_path)
    assert Backoff.load(tmp_path) == b


def test_verdicts():
    assert verdict("FREEAGENT", True, False, 3) == ACT_NOW
    assert verdict("WAIVERS", True, False, 3) == CLAIM_EARLY
    assert verdict("WAIVERS", True, True, 3) == "BLOCKED"
    assert verdict("FREEAGENT", True, False, 0) == "NO ACQUISITIONS"
    assert verdict("FREEAGENT", False, False, 3) == "watch"
    assert verdict("ONTEAM", True, False, 3) == "gone"


def view(name, gp, fpg):
    return PlayerView(name, "X", "C", ["C"], "BE", "ACTIVE", gp, 30, fpg, fpg, fpg, fpg, fpg, 1.0, fpg)


def asset(name, fp, days, status="ROSTER", gp=20):
    return Asset(name, ALL, fp, {p: TIP for p in days}, "BE", 0, status, view(name, gp, fp), player_id=hash(name) % 999)


def test_dropped_star_beats_our_cheapest_drop():
    roster = [asset(f"r{i}", 30, [52, 54, 60, 61]) for i in range(12)] + [asset("scrub", 12, [52, 60])]
    now = {52: datetime.min, 54: datetime.min}
    fa_pool = [asset("streamer", 15, [60, 61], "FREEAGENT")]
    repl = Replacement.from_pool(fa_pool, 56)
    star = asset("star", 40, [52, 54, 60, 61], "FREEAGENT")
    m, beats = value_drop(roster, star, [52, 54], now, 56, repl)
    assert beats and m.drop.name == "scrub" and m.week_gain > 0
    meh = asset("meh", 13, [60], "FREEAGENT")       # no game this matchup, barely better per game
    m2, beats2 = value_drop(roster, meh, [52, 54], now, 56, repl)
    assert not beats2 and m2.week_gain == 0 and m2.drop.name == "scrub"   # cheapest drop shown anyway


def test_drop_text_waivers_and_proposal():
    m = NS(vor_add=120, drop=NS(name="scrub"), drop_cost=10, week_gain=15.0, ros_delta=110)
    p = Proposal("add_drop", {"add": "star"}, "ADD star, DROP scrub", "", 15.0, 110, "", None)
    a = DropAlert("X", "star", "WAIVERS", datetime(2026, 12, 9, 3), 9, 10, m, True, CLAIM_EARLY, p)
    s = drop_text(a)
    assert s.startswith("**CLAIM EARLY**: X dropped star") and "clears Wed 03:00 ET" in s
    assert "#9 of 10 in waiver order" in s and p.id in s
    assert drop_text(DropAlert("X", "star", "ONTEAM")).endswith("(already picked up again).")


def test_race_and_top5_lines(top5):
    before = {"A": 1000, "B": 990, "C": 980, "D": 970, "E": 960, "ME": 950, "F": 900}
    assert race(before, "ME") == (6, -10)
    after = dict(before, ME=965, D=940)
    assert race(after, "ME") == (4, 25)
    lines = top5_lines(before, after, "ME", {"D", "F"})
    assert lines[0] == "Top-5 race: we were #6 (-10), now #4 (+25)"
    assert "D: projected 970 -> 940 (-30), #4 -> #6" in lines
    assert "no earlier projection" in top5_lines(None, after, "ME", {"D"})[0]


def test_alert_proposals_merge_and_decide_finds_them(tmp_path):
    from agents.orchestrator import find_proposal
    p1 = Proposal("add_drop", {"add": "a", "drop": "b"}, "ADD a, DROP b", "", 1.0, 1, "", None)
    p2 = Proposal("add_drop", {"add": "c", "drop": "b"}, "ADD c, DROP b", "", 1.0, 1, "", None)
    append_alert_proposals([p1], T0, tmp_path)
    f = append_alert_proposals([p1, p2], T0, tmp_path)
    assert f.name == "2026-12-08.alerts.proposals.json"
    assert find_proposal(p2.id, tmp_path).title == "ADD c, DROP b"
    # A daily file for the same day doesn't push the alerts file out of the 7-day lookback.
    for d in range(1, 8):
        (tmp_path / f"2026-12-{d:02d}.proposals.json").write_text('{"proposals": []}', encoding="utf-8")
    assert find_proposal(p1.id, tmp_path).title == "ADD a, DROP b"
