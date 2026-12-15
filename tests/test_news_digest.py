"""News digest: urgency, team changes, feed/ESPN team mismatch, 'new since the last run' per channel."""
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.news_digest import (WatchPlayer, alert_text, build_digest, feed_mismatch, news_lines,  # noqa: E402
                                summary_line, team_changes, urgency, watch_list)
from agents.news_monitor import NewsItem, tag  # noqa: E402
from agents.web_news import WebItem  # noqa: E402

NOW = datetime(2026, 12, 13, 20, 0)


def item(head, story="", hours_ago=1, source="NBC", seen_hours_ago=None, team=None):
    t = NOW - timedelta(hours=hours_ago)
    seen = None if seen_hours_ago is None else NOW - timedelta(hours=seen_hours_ago)
    return NewsItem(t, head, story, tag(f"{head} {story}"), source, False, team, f"{source}:{head}", seen)


def test_urgency_ignores_recaps():
    assert urgency("Plays 20 minutes off bench. Murray logged eight points across 20 minutes.") == []
    assert urgency("Sits second half of back-to-back") == []
    assert urgency("Scores 22 points Saturday") == []
    assert urgency("Ruled out against Nets") == ["OUT"]
    assert urgency("Pritchard (personal) is out for Sunday's game") == ["OUT"]
    assert urgency("Doe (ankle) is questionable for Monday") == ["injury"]
    assert urgency("Will start Friday in place of Smith") == ["role"]
    assert urgency("Moved to the bench as Jones returns") == ["role"]
    assert urgency("George was traded to Boston") == ["trade"]
    assert urgency("Waived by Minnesota") == ["trade"]


def test_watch_list_groups_without_duplicates():
    p = lambda pid, n, t: SimpleNamespace(playerId=pid, name=n, proTeam=t)  # noqa: E731
    me = SimpleNamespace(roster=[p(1, "A", "BOS"), p(2, "B", "LAL")])
    opp = SimpleNamespace(roster=[p(3, "C", "MIA")])
    w = watch_list(me, opp, [(4, "D"), (1, "A")])
    assert [(x.pid, x.group, x.team) for x in w] == [(1, "ours", "BOS"), (2, "ours", "LAL"), (3, "opp", "MIA"),
                                                      (4, "fa", None)]


def test_team_changes_seed_then_detect():
    ch, snap = team_changes({1: ("Paul George", "PHL")}, None, NOW)
    assert ch == [] and snap["teams"] == {"1": ["Paul George", "PHL"]}
    ch, snap = team_changes({1: ("Paul George", "BOS"), 2: ("New Guy", "MIA")}, snap, NOW + timedelta(hours=1))
    assert [(c["name"], c["old"], c["new"]) for c in ch] == [("Paul George", "PHL", "BOS")]
    assert len(snap["log"]) == 1 and snap["teams"]["2"] == ["New Guy", "MIA"]
    ch, snap = team_changes({1: ("Paul George", "BOS")}, snap, NOW + timedelta(hours=2))
    assert ch == [] and "2" in snap["teams"]               # no repeat; missing players keep their entry
    ch, _ = team_changes({1: ("Paul George", "BOS")}, snap, NOW + timedelta(days=30))
    assert _["log"] == []                                   # old log entries expire


def web(team, hours_ago=2):
    return WebItem("RotoWire", "rotowire:1", "Paul George", team, NOW - timedelta(hours=hours_ago), "h", "s")


def test_feed_mismatch():
    w = WatchPlayer(1, "Paul George", "ours", "PHL")
    assert feed_mismatch(w, [web("BOS")], NOW).team == "BOS"
    assert feed_mismatch(w, [web("PHL"), web("BOS", 30)], NOW) is None      # newest item agrees with ESPN
    assert feed_mismatch(w, [web("BOS", 24 * 5)], NOW) is None             # too old
    assert feed_mismatch(WatchPlayer(1, "x", "ours", None), [web("BOS")], NOW) is None


def setup():
    watch = [WatchPlayer(1, "Jane Doe", "ours", "PHL"), WatchPlayer(2, "Opp Guy", "opp", "MIA"),
             WatchPlayer(3, "Free Al", "fa", "UTA")]
    news = {1: [item("Jane Doe ruled out Sunday", "Doe (ankle) is out for Sunday.", seen_hours_ago=1)],
            2: [item("Scores 22 points Saturday", "Guy had 22 points.", seen_hours_ago=1)],
            3: [item("Al will start Monday", "Al will start in place of Smith.", hours_ago=3, source="ESPN")]}
    return watch, news


def test_report_first_run_shows_last_day_and_lines():
    watch, news = setup()
    d, st = build_digest("report", watch, news, {}, NOW, {}, [])
    assert [(e.player.name, e.urgent) for e in d.entries] == [("Jane Doe", ["OUT"]), ("Free Al", ["role"])]
    assert d.quiet == {"opp": 1} and st["last_run"] == NOW.isoformat(timespec="seconds")
    md = "\n".join(news_lines(d))
    assert "**Our players**" in md and "[OUT] **Jane Doe**" in md and "1 other new item" in md
    assert summary_line(d).startswith("News: 1 urgent")


def test_alerts_first_run_seeds_then_only_newer_items():
    watch, news = setup()
    d, st = build_digest("alerts", watch, news, {}, NOW, {}, [])
    assert d.seeded and d.entries == [] and alert_text(d) is None
    later = NOW + timedelta(minutes=5)
    news[2].append(item("Opp Guy downgraded to doubtful", "Guy (knee) is doubtful for Monday.", hours_ago=0,
                        seen_hours_ago=-0.05))    # first seen after the last poll
    d, st = build_digest("alerts", watch, news, {}, later, st, [])
    assert [(e.player.name, e.urgent) for e in d.entries] == [("Opp Guy", ["injury"])]
    assert alert_text(d).startswith("**News**") and "OPP [injury] **Opp Guy**" in alert_text(d)
    d, st = build_digest("alerts", watch, news, {}, later + timedelta(minutes=5), st, [])
    assert d.entries == []                          # nothing newer than the last poll


def test_second_source_repeat_is_not_flagged_again():
    watch, news = setup()
    _, st = build_digest("report", watch, news, {}, NOW, {}, [])
    news[1].insert(0, item("Ruled out against Nets", "Doe (ankle) is listed as out for Sunday's game.",
                           hours_ago=0, source="RotoWire", seen_hours_ago=-0.1))
    d, _ = build_digest("report", watch, news, {}, NOW + timedelta(hours=1), st, [])
    assert d.entries == []


def test_alerts_only_ours_and_opponent_and_team_changes():
    watch, news = setup()
    _, st = build_digest("alerts", watch, {}, {}, NOW - timedelta(minutes=5), {}, [])
    changes = [{"pid": 1, "name": "Jane Doe", "old": "PHL", "new": "BOS", "at": NOW.isoformat()},
               {"pid": 99, "name": "Nobody", "old": "A", "new": "B", "at": NOW.isoformat()}]
    wn = {2: [WebItem("NBC", "nbc:x", "Opp Guy", "CHI", NOW - timedelta(hours=1), "h", "s")]}
    d, st2 = build_digest("alerts", watch, news, wn, NOW, st, changes)
    text = alert_text(d)
    assert "Free Al" not in text                                     # free agents: report only
    assert "Team change: OUR player Jane Doe PHL -> BOS" in text
    assert "NBC lists opponent's Opp Guy with CHI" in text and "Nobody" not in text
    d, _ = build_digest("alerts", watch, {}, wn, NOW + timedelta(minutes=5), st2, [])
    assert d.mismatches == []                                        # each (player, team) once


# ---------------- status snapshots ----------------

def test_status_changes_seed_then_flag_without_news():
    from agents.news_digest import NewsDigest, news_lines, status_changes, status_text
    ch, snap = status_changes({1: ("Evan Mobley", "OUT", "2026-12-10"), 2: ("Zion", "ACTIVE", None)}, None,
                              datetime(2026, 12, 9, 8))
    assert ch == [] and snap["players"]["1"] == ["Evan Mobley", "OUT", "2026-12-10"]
    # Dec 11: the "as soon as Dec 10" return day passed, still OUT -> flagged once, though no news says so.
    ch, snap = status_changes({1: ("Evan Mobley", "OUT", None), 2: ("Zion", "ACTIVE", None)}, snap,
                              datetime(2026, 12, 11, 8))
    assert [c["kind"] for c in ch] == ["return_passed"] and "return day Dec 10 has passed" in ch[0]["text"]
    ch, snap = status_changes({1: ("Evan Mobley", "OUT", None)}, snap, datetime(2026, 12, 11, 9))
    assert ch == []                                                   # not repeated
    ch, snap = status_changes({1: ("Evan Mobley", "OUT", "2026-12-15")}, snap, datetime(2026, 12, 12, 8))
    assert [c["kind"] for c in ch] == ["pushed_back"]
    ch, snap = status_changes({1: ("Evan Mobley", "DAY_TO_DAY", "2026-12-15"), 2: ("Zion", "OUT", None)}, snap,
                              datetime(2026, 12, 13, 8))
    assert sorted((c["name"], c["old"], c["new"]) for c in ch) == [("Evan Mobley", "OUT", "DAY_TO_DAY"),
                                                                  ("Zion", "ACTIVE", "OUT")]
    d = NewsDigest("report", None, status=ch, groups={1: "ours", 2: "opp"})
    text = "\n".join(news_lines(d))
    assert "Status changes" in text and "OUR Evan Mobley: status OUT -> DAY_TO_DAY" in text
    assert status_text(ch[0], {}).startswith(ch[0]["text"])


def test_seeding_never_flags_an_old_return_day():
    from agents.news_digest import status_changes
    _, snap = status_changes({1: ("A", "OUT", "2026-12-01")}, None, datetime(2026, 12, 13))
    ch, _ = status_changes({1: ("A", "OUT", "2026-12-01")}, snap, datetime(2026, 12, 13, 1))
    assert ch == []


def test_return_day_prefers_espn_then_news():
    from datetime import date

    from agents.news_digest import return_day
    espn = SimpleNamespace(expected_return_date=date(2026, 12, 20))
    assert return_day(espn, []) == "2026-12-20"
    none = SimpleNamespace(expected_return_date=None)
    it = NewsItem(datetime(2026, 12, 8, 10), "Mobley (calf) out", "He could return as soon as Dec. 10.")
    assert return_day(none, [it]) == "2026-12-10"


def test_status_actions_escalate_ir_lock_and_ask_for_a_rerun():
    from agents.news_digest import status_actions

    def ch(pid, name, old, new):
        return {"pid": pid, "name": name, "kind": "status", "old": old, "new": new, "at": "2026-12-14T21:44:00",
                "text": f"{name}: status {old} -> {new}"}
    groups = {1: "ours", 2: "ours", 3: "opp", 4: "ours"}
    # Live Dec 14 21:44: Barrett OUT -> DAY_TO_DAY while on our IR = the IR lock blocks every add.
    lines, reason = status_actions([ch(1, "RJ Barrett", "OUT", "DAY_TO_DAY")], groups, {1}, 3)
    assert "IR LOCK" in lines[0] and "blocks EVERY add" in lines[0] and reason == "RJ Barrett DAY_TO_DAY on IR"
    # Active player ruled OUT: IR-eligible, re-run for the lineup.
    lines, reason = status_actions([ch(2, "Tyrese Maxey", "ACTIVE", "OUT")], groups, {1}, 3)
    assert "IR-eligible (an IR slot is open, 1/3 used)" in lines[0] and reason == "Tyrese Maxey ACTIVE -> OUT"
    # Opponent changes and our IR player staying out: no re-run.
    assert status_actions([ch(3, "Jayson Tatum", "OUT", "DAY_TO_DAY"), ch(4, "X", "OUT", "INJURY_RESERVE")],
                          groups, {4}, 3) == ([], None)


def test_rerun_reason_reaches_the_game_night_label(tmp_path):
    from datetime import datetime

    from core.run_schedule import RECOMPUTE, PlannedRun, RunState, record_full_run, set_recompute_pending
    now = datetime(2026, 12, 14, 21, 44)
    set_recompute_pending(now, tmp_path, "RJ Barrett DAY_TO_DAY on IR")
    set_recompute_pending(now, tmp_path, "Tyrese Maxey ACTIVE -> OUT")
    st = RunState.load(tmp_path)
    assert st.recompute_pending and st.recompute_reason == "RJ Barrett DAY_TO_DAY on IR; Tyrese Maxey ACTIVE -> OUT"
    run = PlannedRun(RECOMPUTE, now, now, 56, (now,), note=st.recompute_reason)
    assert run.label.startswith("Re-run: RJ Barrett")
    record_full_run(now, tmp_path)
    st = RunState.load(tmp_path)
    assert not st.recompute_pending and st.recompute_reason is None


def test_return_day_skips_passed_days_and_snaps_to_his_next_game():
    from datetime import date

    from agents.news_digest import return_day
    # Live Dec 14: Barrett rested Monday (back Tuesday at the earliest), Toronto's next game is Wednesday.
    sched = {"57": {"date": datetime(2026, 12, 16, 19, 30)}, "59": {"date": datetime(2026, 12, 18, 19, 30)}}
    p = SimpleNamespace(expected_return_date=None, schedule=sched)
    rest = NewsItem(datetime(2026, 12, 14, 12, 52), "Resting Monday",
                    "Barrett (hamstring injury management) has been ruled out for Monday's game against the Hornets.")
    stale = NewsItem(datetime(2026, 12, 7, 10), "Out", "His next chance to suit up will come Thursday.")
    now = datetime(2026, 12, 14, 23)
    assert return_day(p, [rest, stale], now) == "2026-12-16"
    assert return_day(p, [stale], now) is None              # Dec 10 passed: no current return day
    p.expected_return_date = date(2026, 12, 18)
    assert return_day(p, [rest], now) == "2026-12-18"
