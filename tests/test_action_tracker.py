"""Action tracking against synthetic ESPN activity items (placeholder teams: we are team 7, "Team A")."""
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.action_tracker import (GRACE, Tracked, conflict, finish_recompute, footprint,  # noqa: E402
                                   open_proposals, parse_events, read_proposal_files, run_tracking, save_state, track)
from core.proposal import Proposal  # noqa: E402

US, THEM, OTHER = 7, 5, 3
T0 = datetime(2026, 12, 12, 10)          # proposals first seen
CLOSES = datetime(2026, 12, 12, 19)      # first tip
SLOT = {"PG": 0, "SG": 1, "SF": 2, "PF": 3, "C": 4, "G": 5, "F": 6, "UT": 11, "BE": 12, "IR": 13}
NAMES = {1: "Player One", 2: "Player Two", 3: "Player Three", 4: "Player Four", 5: "Player Five",
         6: "Player Six", 9: "Player Nine"}
_n = [0]


def ms(dt):
    return int(dt.timestamp() * 1000)


def msg(typ, pid, **kw):
    _n[0] += 1
    return {"messageTypeId": typ, "targetId": pid, "id": f"m{_n[0]}", **kw}


def topic(when, *messages, period=None):
    _n[0] += 1
    t = {"id": f"t{_n[0]}", "date": ms(when), "messages": list(messages)}
    if period is not None:
        t["targetId"] = period
    return t


def fa_add(pid, team=US):
    return msg(178, pid, to=team)


def drop(pid, team=US):
    return msg(239, pid, **{"for": team, "from": SLOT["BE"], "to": -1})


def moved(pid, frm, to, team=US):
    return msg(188, pid, **{"for": team, "from": SLOT[frm], "to": SLOT[to]})


def traded(pid, frm, to):
    return msg(244, pid, **{"from": frm, "to": to})


def prop(kind, move, closes=CLOSES, title="t"):
    move = {**move, "period": move.get("period", 52), "closes_at": closes.isoformat(timespec="minutes")}
    return Proposal(kind, move, title, "why", 1.0, 0.0, "x", closes)


def add_drop(add_id, drop_id, closes=CLOSES, via="free_agent"):
    return prop("add_drop", {"add": NAMES.get(add_id, "x"), "add_id": add_id, "drop": NAMES.get(drop_id, "x"),
                             "drop_id": drop_id, "via": via}, closes)


def ir_drop(act, drop_id):
    return prop("ir", {"action": "activate_drop", "activate": NAMES[act], "activate_id": act,
                       "drop": NAMES[drop_id], "drop_id": drop_id})


def opened(*ps, seen=T0):
    return {p.id: Tracked(p, seen, "f") for p in ps}


def run(open_, topics, now, slots=None):
    return track(open_, parse_events(topics, US), lambda per: (slots or {}).get(per), now, names=NAMES)


def decisions(rep):
    return {e["id"]: e["decision"] for e in rep.entries}


# ---------------- parsing ----------------

def test_parse_events_keeps_only_our_team_by_id():
    ts = [topic(T0, fa_add(1), drop(2)),
          topic(T0, fa_add(3, team=THEM), msg(179, 4, to=THEM)),
          topic(T0, traded(5, US, THEM), traded(6, THEM, US)),
          topic(T0, moved(9, "IR", "BE"), moved(1, "BE", "PG", team=THEM), period=52)]
    evs = parse_events(ts, US)
    kinds = sorted((e.kind, e.player_id) for e in evs)
    assert kinds == [("add", 1), ("drop", 2), ("slot", 9), ("trade_in", 6), ("trade_out", 5)]
    slot = next(e for e in evs if e.kind == "slot")
    assert (slot.from_slot, slot.to_slot, slot.period) == ("IR", "BE", 52)
    assert next(e for e in evs if e.kind == "trade_out").other_team == THEM


# ---------------- matching each kind ----------------

def test_add_drop_taken_with_espn_time():
    p = add_drop(1, 2)
    when = T0 + timedelta(hours=2)
    rep = run(opened(p), [topic(when, fa_add(1), drop(2))], T0 + timedelta(hours=3))
    (e,) = rep.entries
    assert (e["decision"], e["at"], e["source"]) == ("taken", when.isoformat(timespec="seconds"), "tracker")
    assert rep.recompute and not rep.open


def test_add_drop_needs_both_halves_and_our_team():
    p = add_drop(1, 2)
    rep = run(opened(p), [topic(T0 + timedelta(hours=1), fa_add(1, team=THEM))], T0 + timedelta(hours=2))
    assert rep.entries == [] and p.id in rep.open           # another team's add is not ours
    rep = run(opened(p), [topic(T0 + timedelta(hours=1), fa_add(1, team=THEM), drop(2))], T0 + timedelta(hours=2))
    (e,) = rep.entries                                       # our drop alone: the proposal can't happen as made
    assert (e["decision"], e["by"]) == ("cancelled", "own move") and e["note"].startswith("same drop")


def test_ir_activate_drop_and_swap():
    a = ir_drop(9, 2)
    swap = prop("ir", {"action": "activate_swap", "activate": NAMES[3], "activate_id": 3,
                       "to_ir": NAMES[4], "to_ir_id": 4})
    when = T0 + timedelta(hours=4)
    ts = [topic(when, drop(2), moved(9, "IR", "BE")),
          topic(when, moved(4, "PF", "IR"), moved(3, "IR", "UT"), period=52)]
    rep = run(opened(a, swap), ts, when + timedelta(minutes=5))
    assert decisions(rep) == {a.id: "taken", swap.id: "taken"}


def test_trade_matches_exact_sides_only():
    t = prop("trade", {"with": "Team B", "give": ["Player Five"], "give_ids": [5],
                       "get": ["Player Six"], "get_ids": [6]})
    bigger = prop("trade", {"with": "Team B", "give": ["Player Five", "Player One"], "give_ids": [5, 1],
                            "get": ["Player Six"], "get_ids": [6]})
    when = T0 + timedelta(hours=1)
    rep = run(opened(t, bigger), [topic(when, traded(5, US, THEM), traded(6, THEM, US))], when)
    assert decisions(rep)[t.id] == "taken"
    assert decisions(rep)[bigger.id] == "cancelled"      # same players leave: can't happen any more


def test_lineup_from_roster_slots_and_feed_time():
    p = prop("lineup", {"period": 52, "changes": [["Player One", "BE", "UT"], ["Player Two", "G", "BE"],
                                                  ["Player Three", "UT", "G"]]})
    slots = {52: {"Player One": (1, "F"), "Player Two": (2, "BE"), "Player Three": (3, "G")}}
    when = T0 + timedelta(hours=1)
    ts = [topic(when, moved(1, "BE", "F"), moved(2, "G", "BE"), period=52)]
    rep = run(opened(p), ts, when + timedelta(minutes=1), slots)
    (e,) = rep.entries
    assert e["decision"] == "taken" and e["at"] == when.isoformat(timespec="seconds")  # F is a starting slot too


def test_lineup_partial_stays_open_then_not_taken():
    p = prop("lineup", {"period": 52, "changes": [["Player One", "BE", "UT"], ["Player Two", "G", "BE"]]})
    slots = {52: {"Player One": (1, "UT"), "Player Two": (2, "G")}}
    rep = run(opened(p), [], CLOSES - timedelta(hours=1), slots)
    assert rep.entries == [] and p.id in rep.open
    rep = run(opened(p), [], CLOSES + GRACE + timedelta(minutes=1), slots)
    (e,) = rep.entries
    assert e["decision"] == "not taken" and e["note"].startswith("1 of 2 changes in place")


# ---------------- expiry ----------------

def test_not_taken_after_deadline_and_late_move_noted():
    p = add_drop(1, 2)
    assert run(opened(p), [], CLOSES + GRACE - timedelta(minutes=1)).entries == []   # still open
    late = CLOSES + timedelta(hours=3)
    rep = run(opened(p), [topic(late, fa_add(1), drop(2))], late + timedelta(minutes=5))
    (e,) = rep.entries
    assert e["decision"] == "not taken" and "after the deadline" in e["note"] and e["at"] is None


def test_waiver_claims_get_until_the_waiver_run():
    p = add_drop(1, 2, via="waivers")
    when = CLOSES + timedelta(hours=10)   # claim placed in time, processed overnight
    rep = run(opened(p), [topic(when, msg(180, 1, to=US), drop(2))], when + timedelta(minutes=1))
    assert decisions(rep) == {p.id: "taken"}


def test_move_before_the_proposal_existed_does_not_count():
    p = add_drop(1, 2)
    rep = run(opened(p), [topic(T0 - timedelta(hours=2), fa_add(1), drop(2))], CLOSES + timedelta(hours=1))
    assert decisions(rep) == {p.id: "not taken"}


def test_keep_on_ir():
    keep = prop("ir", {"action": "keep", "player": NAMES[9], "player_id": 9})
    rep = run(opened(keep), [], CLOSES + timedelta(hours=1))
    assert decisions(rep) == {keep.id: "taken"} and rep.entries[0]["at"] == CLOSES.isoformat(timespec="seconds")
    # activated by hand (no proposal for that): the keep is cancelled as soon as it happens
    rep = run(opened(keep), [topic(T0 + timedelta(hours=1), moved(9, "IR", "BE"))], T0 + timedelta(hours=2))
    assert decisions(rep) == {keep.id: "cancelled"} and rep.entries[0]["by"] == "own move"


# ---------------- conflicts ----------------

def test_conflict_cancellation_after_a_match():
    taken = add_drop(1, 2)
    same_drop = add_drop(3, 2)
    same_add = add_drop(1, 4)
    ir_same_drop = ir_drop(9, 2)
    lineup_with_dropped = prop("lineup", {"period": 52, "changes": [["Player Two", "BE", "UT"]]})
    trade_giving_dropped = prop("trade", {"with": "Team B", "give": ["Player Two"], "give_ids": [2],
                                          "get": ["Player Six"], "get_ids": [6]})
    unrelated = add_drop(5, 6)
    o = opened(taken, same_drop, same_add, ir_same_drop, lineup_with_dropped, trade_giving_dropped, unrelated)
    when = T0 + timedelta(hours=1)
    rep = run(o, [topic(when, fa_add(1), drop(2))], when + timedelta(minutes=1), {52: {}})
    d = decisions(rep)
    assert d[taken.id] == "taken"
    for p in (same_drop, same_add, ir_same_drop, lineup_with_dropped, trade_giving_dropped):
        assert d[p.id] == "cancelled", p.kind
    assert unrelated.id not in d and set(rep.open) == {unrelated.id}
    notes = {e["id"]: e["note"] for e in rep.entries}
    assert notes[same_drop.id] == f"same drop: {taken.id} (taken)"
    assert rep.recompute


def test_ir_options_for_the_same_player_cancel_each_other():
    a, b = ir_drop(9, 2), ir_drop(9, 4)
    keep = prop("ir", {"action": "keep", "player": NAMES[9], "player_id": 9})
    when = T0 + timedelta(hours=1)
    rep = run(opened(a, b, keep), [topic(when, drop(4), moved(9, "IR", "BE"))], when)
    assert decisions(rep) == {b.id: "taken", a.id: "cancelled", keep.id: "cancelled"}


def test_lineup_same_slot_conflict():
    x = prop("lineup", {"period": 52, "changes": [["Player One", "BE", "UT"]]})
    y = prop("lineup", {"period": 52, "changes": [["Player Four", "BE", "UT"]]})
    z = prop("lineup", {"period": 53, "changes": [["Player One", "BE", "UT"]]})
    assert conflict(footprint(x), y) == "same lineup slot"
    assert conflict(footprint(x), z) is None


def test_same_move_proposed_twice_newest_taken_older_cancelled():
    old = add_drop(1, 2, closes=CLOSES + timedelta(days=1))   # yesterday's id (other period)
    new = prop("add_drop", {"add": NAMES[1], "add_id": 1, "drop": NAMES[2], "drop_id": 2,
                            "via": "free_agent", "period": 53})
    o = {old.id: Tracked(old, T0 - timedelta(days=1)), new.id: Tracked(new, T0)}
    when = T0 + timedelta(hours=1)
    rep = run(o, [topic(when, fa_add(1), drop(2))], when)
    assert decisions(rep) == {new.id: "taken", old.id: "cancelled"}
    assert next(e for e in rep.entries if e["id"] == old.id)["note"] == f"same move as {new.id} (taken)"


def test_own_unproposed_trade_cancels_proposals_with_those_players():
    p = add_drop(3, 5)
    when = T0 + timedelta(hours=1)
    rep = run(opened(p), [topic(when, traded(5, US, OTHER), traded(1, OTHER, US))], when)
    assert decisions(rep) == {p.id: "cancelled"}
    assert rep.own_moves and "trade out Player Five" in rep.own_moves[0]
    # a move that happened before the proposal was made doesn't touch it
    rep = run(opened(p), [topic(T0 - timedelta(hours=3), traded(5, US, OTHER))], T0 + timedelta(hours=1))
    assert rep.entries == []


# ---------------- files ----------------

def write_props(d, day, gen, props, alerts=False):
    f = d / f"{day}.{'alerts.' if alerts else ''}proposals.json"
    f.write_text(json.dumps({"generated": gen.isoformat(), "proposals": [p.to_dict() for p in props]}, default=str),
                 encoding="utf-8")


class FakeLeague:
    def __init__(self, topics, slots=None):
        self.topics, self.slots, self.player_map = topics, slots or {}, NAMES
        self.espn_request = self

    def league_get(self, extend="", params=None, headers=None):
        if extend == "/communication/":
            return {"topics": self.topics}
        per = params["scoringPeriodId"]
        return {"teams": [{"id": US, "roster": {"entries": [
            {"playerId": pid, "lineupSlotId": SLOT[s], "playerPoolEntry": {"player": {"fullName": n}}}
            for n, (pid, s) in self.slots.get(per, {}).items()]}}]}


class Me:
    team_id = US
    team_name = "Team A"


def test_round_trip_files_state_and_recompute(tmp_path):
    reports, cache = tmp_path / "reports", tmp_path / "cache"
    reports.mkdir()
    a, b, c = add_drop(1, 2), add_drop(3, 2), add_drop(5, 6)
    write_props(reports, "2026-12-12", T0, [a, b])
    write_props(reports, "2026-12-12", T0 + timedelta(minutes=30), [c], alerts=True)
    assert set(read_proposal_files(reports)) == {a.id, b.id, c.id}
    # the daily file gets rewritten without `a`: the remembered state still tracks it
    save_state(open_proposals(reports, cache, []), T0, cache)
    write_props(reports, "2026-12-12", T0 + timedelta(hours=1), [b])
    when = T0 + timedelta(hours=2)
    lg = FakeLeague([topic(when, fa_add(1), drop(2))])
    rep = run_tracking(lg, Me(), when + timedelta(minutes=5), reports, cache)
    assert decisions(rep) == {a.id: "taken", b.id: "cancelled"} and set(rep.open) == {c.id}
    logged = [json.loads(x) for x in (reports / "decisions.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["id"], x["decision"]) for x in logged] == [(a.id, "taken"), (b.id, "cancelled")]
    # the recompute proposes a new move; `c` isn't in it any more -> superseded, the new one is tracked
    new = add_drop(4, 6)
    sup = finish_recompute(rep, [new], when + timedelta(minutes=6), reports, cache)
    assert [(x["id"], x["decision"]) for x in sup] == [(c.id, "superseded")]
    again = run_tracking(lg, Me(), when + timedelta(minutes=10), reports, cache)
    assert again.entries == [] and set(again.open) == {new.id}   # nothing logged twice


def test_dry_run_writes_nothing(tmp_path):
    reports, cache = tmp_path / "reports", tmp_path / "cache"
    reports.mkdir()
    a = add_drop(1, 2)
    write_props(reports, "2026-12-12", T0, [a])
    when = T0 + timedelta(hours=1)
    rep = run_tracking(FakeLeague([topic(when, fa_add(1), drop(2))]), Me(), when, reports, cache, write=False)
    assert decisions(rep) == {a.id: "taken"}
    assert not (reports / "decisions.jsonl").exists() and not cache.exists()


def test_report_lines_and_markdown_section():
    from agents.formatting import tracking_lines
    p, q = add_drop(1, 2), add_drop(3, 2)
    when = T0 + timedelta(hours=1)
    rep = run(opened(p, q), [topic(when, fa_add(1), drop(2))], when)
    lines = tracking_lines(rep)
    assert lines[0].startswith(f"TAKEN `{p.id}` add_drop") and "Sat Dec 12 11:00" in lines[0]
    assert lines[1].startswith(f"CANCELLED `{q.id}`") and "(same drop:" in lines[1]
    assert "(same drop" not in tracking_lines(rep, short=True)[1]


def test_retroactive_match_does_not_cancel_proposals_already_expired():
    old = add_drop(3, 2, closes=CLOSES)                       # expired Dec 12 19:00
    new = add_drop(1, 2, closes=CLOSES + timedelta(days=1))   # open when the move happens on Dec 13
    o = {old.id: Tracked(old, T0), new.id: Tracked(new, T0 + timedelta(days=1))}
    when = CLOSES + timedelta(hours=16)
    rep = run(o, [topic(when, fa_add(1), drop(2))], when + timedelta(days=1))   # tracker ran late
    assert decisions(rep) == {new.id: "taken", old.id: "not taken"}


def test_keep_reproposed_next_day_logged_once():
    a = prop("ir", {"action": "keep", "player": NAMES[9], "player_id": 9, "period": 50})
    b = prop("ir", {"action": "keep", "player": NAMES[9], "player_id": 9, "period": 51})
    o = {a.id: Tracked(a, T0 - timedelta(days=1)), b.id: Tracked(b, T0)}
    rep = run(o, [], CLOSES + timedelta(hours=1))
    assert decisions(rep) == {b.id: "taken", a.id: "cancelled"}


def test_halves_of_different_moves_do_not_pair_up():
    p = ir_drop(9, 2)
    ts = [topic(T0 + timedelta(hours=1), drop(2), moved(3, "IR", "BE")),       # drop 2 with another activation
          topic(T0 + timedelta(hours=7), drop(4), moved(9, "IR", "BE"))]       # 9 activated with another drop
    rep = run(opened(p), ts, CLOSES + timedelta(hours=1))
    assert [e["decision"] for e in rep.entries if e["id"] == p.id] == ["cancelled"]   # its drop went elsewhere
    late = [topic(CLOSES + timedelta(hours=2), drop(2)), topic(CLOSES + timedelta(hours=20), moved(9, "IR", "BE"))]
    rep = run(opened(p), late, CLOSES + timedelta(days=1))
    assert decisions(rep) == {p.id: "not taken"} and rep.entries[0]["note"] == ""


def test_track_and_recompute_reruns_only_after_a_match(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from agents import action_tracker, orchestrator
    reports, cache = tmp_path / "reports", tmp_path / "cache"
    reports.mkdir()
    a, other = add_drop(1, 2), add_drop(5, 6)
    write_props(reports, "2026-12-12", T0, [a, other])
    runs = []
    fresh = add_drop(4, 6)
    monkeypatch.setattr(orchestrator, "run_daily", lambda lg, me, year, now: runs.append(now) or NS(proposals=[fresh]))
    monkeypatch.setattr(orchestrator, "write_report", lambda r, d: None)
    quiet = FakeLeague([])
    rep, daily = action_tracker.track_and_recompute(quiet, Me(), 2027, T0 + timedelta(hours=1), None, reports, cache)
    assert daily is None and runs == [] and rep.entries == []
    when = T0 + timedelta(hours=2)
    refreshed = []
    rep, daily = action_tracker.track_and_recompute(FakeLeague([topic(when, fa_add(1), drop(2))]), Me(), 2027,
                                                    when, lambda: refreshed.append(1) or (quiet, Me()), reports, cache)
    assert runs == [when] and refreshed == [1] and daily.tracking is rep
    assert decisions(rep) == {a.id: "taken", other.id: "superseded"}


def test_recompute_without_time_left_is_deferred_to_the_next_full_run(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from agents import action_tracker, orchestrator
    from core.run_schedule import RunState
    reports, cache = tmp_path / "reports", tmp_path / "cache"
    reports.mkdir()
    a, other = add_drop(1, 2), add_drop(5, 6)
    write_props(reports, "2026-12-12", T0, [a, other])
    runs = []
    fresh = add_drop(4, 6)
    monkeypatch.setattr(orchestrator, "run_daily", lambda lg, me, year, now: runs.append(now) or NS(proposals=[fresh]))
    monkeypatch.setattr(orchestrator, "write_report", lambda r, d: None)
    when = T0 + timedelta(hours=2)
    rep, daily = action_tracker.track_and_recompute(FakeLeague([topic(when, fa_add(1), drop(2))]), Me(), 2027, when,
                                                    None, reports, cache, can_recompute=lambda: False)
    assert daily is None and runs == [] and rep.deferred and rep.recompute_s is None
    assert decisions(rep) == {a.id: "taken"} and RunState.load(cache).recompute_pending
    # The next full run (game-night due check, or the morning report) tracks nothing new but still recomputes.
    later = when + timedelta(minutes=5)
    r = orchestrator.run_tracked(FakeLeague([topic(when, fa_add(1), drop(2))]), Me(), 2027, later, reports, cache)
    assert runs == [later] and decisions(r.tracking) == {other.id: "superseded"}


def test_timed_recompute_records_a_full_run(tmp_path, monkeypatch):
    from types import SimpleNamespace as NS

    from agents import action_tracker, orchestrator
    from core.run_schedule import RunState
    reports, cache = tmp_path / "reports", tmp_path / "cache"
    reports.mkdir()
    a = add_drop(1, 2)
    write_props(reports, "2026-12-12", T0, [a])
    monkeypatch.setattr(orchestrator, "run_daily", lambda lg, me, year, now: NS(proposals=[]))
    monkeypatch.setattr(orchestrator, "write_report", lambda r, d: None)
    when = T0 + timedelta(hours=2)
    rep, daily = action_tracker.track_and_recompute(FakeLeague([topic(when, fa_add(1), drop(2))]), Me(), 2027, when,
                                                    None, reports, cache, can_recompute=lambda: True)
    assert daily is not None and rep.recompute_s is not None and not rep.deferred
    assert RunState.load(cache).last_full_at() == when


def test_engine_shapes_add_only_activate_only_and_ir_add():
    add_only = prop("add_drop", {"add": NAMES[1], "add_id": 1, "via": "free_agent"})
    act = prop("ir", {"action": "activate", "activate": NAMES[9], "activate_id": 9})
    ir_add = prop("ir", {"action": "ir_add", "to_ir": NAMES[4], "to_ir_id": 4, "add": NAMES[5], "add_id": 5})
    when = T0 + timedelta(hours=2)
    ts = [topic(when, fa_add(1)), topic(when, moved(9, "IR", "BE"), period=52),
          topic(when, moved(4, "PF", "IR"), fa_add(5), period=52)]
    rep = run(opened(add_only, act, ir_add), ts, when + timedelta(minutes=5))
    assert decisions(rep) == {add_only.id: "taken", act.id: "taken", ir_add.id: "taken"}
    assert 5 in footprint(ir_add).joins


def test_a_move_made_just_after_the_first_tip_is_taken_and_says_from_when_it_counts():
    from dataclasses import replace

    from core import league_settings as ls
    p, claim = add_drop(1, 2), add_drop(5, 6, via="waivers")
    ts = [topic(CLOSES + timedelta(minutes=10), fa_add(1), drop(2)), topic(CLOSES + timedelta(hours=9), fa_add(5), drop(6))]
    now = CLOSES + timedelta(hours=10)
    ls.activate(replace(ls.DEFAULT, roster_lock=ls.FIRST_TIP_LOCK))
    notes = {e["id"]: (e["decision"], e["note"]) for e in run(opened(p, claim), ts, now).entries}
    assert notes[p.id][0] == "taken" and "counts from the next game day" in notes[p.id][1]
    assert notes[claim.id] == ("taken", "")                             # a claim is made before and processes later
    ls.activate(ls.DEFAULT)
    assert all(e["note"] == "" for e in run(opened(p, claim), ts, now).entries)
