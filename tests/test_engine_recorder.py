"""engine.recorder: due logic (pure) and a snapshot against a fake league (no network)."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from core.timing import Slate
from engine import recorder, store
from engine.recorder import POST_FINAL, PRE_LOCK, Due

D = datetime(2026, 12, 18)


def slates():
    return [Slate(60, [D.replace(hour=19), D.replace(hour=22)], True),
            Slate(61, [], False),
            Slate(62, [(D + timedelta(days=2)).replace(hour=19, minute=30)], False)]


def test_plan_from_slates_skips_empty_days():
    plan = recorder.plan_from_slates(slates(), 2027)
    keys = [(d.kind, d.period) for d in plan]
    assert keys == [(PRE_LOCK, 60), (POST_FINAL, 60), (PRE_LOCK, 62), (POST_FINAL, 62)]
    pre = plan[0]
    assert pre.at == D.replace(hour=19) - recorder.PRE_LOCK_BEFORE and pre.until == D.replace(hour=19)
    post = plan[1]
    assert post.at == D.replace(hour=22) + timedelta(hours=2, minutes=45)


def test_due_now_latest_per_kind_and_done_respected():
    plan = recorder.plan_from_slates(slates(), 2027)
    assert recorder.due_now(plan, set(), D.replace(hour=12)) == []
    at = D.replace(hour=18, minute=0)
    (d,) = recorder.due_now(plan, set(), at)
    assert (d.kind, d.period) == (PRE_LOCK, 60)
    assert recorder.due_now(plan, {(PRE_LOCK, 2027, 60)}, at) == []
    assert recorder.due_now(plan, set(), D.replace(hour=19, minute=1)) == []      # tipped: too late
    late = (D + timedelta(days=1)).replace(hour=9)                                    # PC woke the next morning
    (d,) = recorder.due_now(plan, set(), late)
    assert (d.kind, d.period) == (POST_FINAL, 60)


def test_plan_cache_round_trip_and_ttl():
    con = store.connect(":memory:")
    plan = recorder.plan_from_slates(slates(), 2027)
    recorder.save_plan(con, plan, D)
    assert recorder.cached_plan(con, D + timedelta(hours=1)) == plan
    assert recorder.cached_plan(con, D + recorder.PLAN_TTL + timedelta(minutes=1)) is None


def pool_entry(pid, inj="ACTIVE", status="ONTEAM", owned=50.0, team=3):
    return {"id": pid, "status": status, "onTeamId": 4 if status == "ONTEAM" else 0,
            "player": {"id": pid, "fullName": f"Player {pid}", "proTeamId": team, "injuryStatus": inj,
                       "injured": inj == "OUT", "lastNewsDate": 1797480033000,
                       "ownership": {"percentOwned": owned}, "stats": []}}


@pytest.fixture
def fake(monkeypatch):
    """A league whose fetches are patched out; records which syncs ran."""
    calls = []
    state = {"pool": [pool_entry(1), pool_entry(2, inj="OUT")], "final_through": 60}
    league = SimpleNamespace(year=2027, scoringPeriodId=61, currentMatchupPeriod=9, pro_schedule={3: {"61": [{}]}})
    bf = recorder.bf
    monkeypatch.setattr(bf, "fetch_pool", lambda lg: [dict(e, player=dict(e["player"])) for e in state["pool"]])
    monkeypatch.setattr(bf, "fetch_cards", lambda lg, ids, top, seasons: calls.append(("cards", tuple(ids))) or [
        {"id": 2, "player": {"injuryDetails": {"expectedReturnDate": [2026, 12, 26], "type": "Knee"}}}])

    def players_and_games(con, lg, now, top, seasons, pool=None):
        calls.append(("games", top))
        cards = {2: {"id": 2, "player": {"injuryDetails": {"expectedReturnDate": [2026, 12, 26]}}}}
        return len(pool), 0, 0, pool, cards
    monkeypatch.setattr(bf, "sync_players_and_games", players_and_games)
    for name in ("sync_lineups", "sync_feed", "sync_standings", "sync_schedule", "sync_scoreboard",
                 "import_web_news", "dedupe_news", "sync_odds"):
        monkeypatch.setattr(bf, name, lambda *a, _n=name, **k: calls.append((_n,)) or 0)
    monkeypatch.setattr(bf, "sync_matchups", lambda *a: calls.append(("sync_matchups",)) or (0, 0))
    monkeypatch.setattr(bf, "sync_espn_news", lambda con, lg, targets, now: calls.append(("news", len(targets)))
                        or (len(targets), 0))
    monkeypatch.setattr(recorder, "decision_window",
                        lambda lg, now: SimpleNamespace(stats_final_through=state["final_through"], target_period=61))
    return league, calls, state


def test_post_final_records_once_and_waits_for_final_stats(fake):
    league, calls, state = fake
    con = store.connect(":memory:")
    due = Due(POST_FINAL, 2027, 61, D, D + timedelta(hours=20))
    assert recorder.record(con, league, due, D, log=lambda *_: None) is None        # 61 not final yet
    assert con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 0
    state["final_through"] = 61
    out = recorder.record(con, league, due, D, log=lambda *_: None)
    assert out["status"] == 2 and ("games", recorder.CARD_PERIODS) in calls and ("sync_lineups",) in calls
    row = con.execute("SELECT injury_status, expected_return FROM player_status WHERE player_id = 2").fetchone()
    assert tuple(row) == ("OUT", "2026-12-26")
    assert recorder.record(con, league, due, D, log=lambda *_: None) is None        # idempotent


def test_status_events_between_snapshots(fake):
    league, calls, state = fake
    con = store.connect(":memory:")
    recorder.record(con, league, Due(PRE_LOCK, 2027, 61, D, D), D, log=lambda *_: None)
    state["pool"] = [pool_entry(1, inj="DAY_TO_DAY"), pool_entry(2, inj="OUT")]
    recorder.record(con, league, Due(PRE_LOCK, 2027, 62, D, D), D + timedelta(days=1), log=lambda *_: None)
    ev = [tuple(r) for r in con.execute("SELECT player_id, old_status, new_status FROM status_events")]
    assert ev == [(1, "ACTIVE", "DAY_TO_DAY")]
    assert ("cards", (2,)) in calls            # pre-lock reads return dates for tagged players only


def test_failed_snapshot_frees_its_key(fake, monkeypatch):
    league, calls, state = fake

    def boom(lg):
        raise ConnectionError("down")
    monkeypatch.setattr(recorder.bf, "fetch_pool", boom)
    con = store.connect(":memory:")
    with pytest.raises(ConnectionError):
        recorder.record(con, league, Due(PRE_LOCK, 2027, 61, D, D), D, log=lambda *_: None)
    assert recorder.done_keys(con) == set()
    assert con.execute("SELECT ok FROM runs").fetchone()[0] == 0


def test_tick_builds_plan_once_and_records_due(fake, monkeypatch):
    league, calls, state = fake
    con = store.connect(":memory:")
    loads = []
    monkeypatch.setattr(recorder, "plan_for", lambda lg: recorder.plan_from_slates(slates(), 2027))
    get = lambda: loads.append(1) or league   # noqa: E731
    assert recorder.tick(con, D.replace(hour=12), get, log=lambda *_: None) == []
    assert len(loads) == 1                                   # plan built
    assert recorder.tick(con, D.replace(hour=12, minute=5), get, log=lambda *_: None) == []
    assert len(loads) == 1                                   # cached plan: no league load
    out = recorder.tick(con, D.replace(hour=18), get, log=lambda *_: None)
    assert [o["kind"] for o in out] == [PRE_LOCK] and len(loads) == 2
    assert recorder.tick(con, D.replace(hour=18, minute=5), get, log=lambda *_: None) == []


def test_tick_reads_the_official_reports_of_the_last_days(monkeypatch):
    con = store.connect(":memory:")
    monkeypatch.setattr(recorder, "plan_for", lambda lg: [])
    for gid, tip in ((1, D - timedelta(days=9)), (2, D - timedelta(days=1)), (3, D)):
        tip = tip.replace(hour=19)
        con.execute("INSERT INTO nba_games(game_id, season, date, tip, season_type) VALUES (?,2027,?,?,2)",
                    (gid, tip.date().isoformat(), tip.isoformat()))
    asked = []
    monkeypatch.setattr(recorder.official, "sync", lambda con, slots, now, log=print: asked.append(slots))
    recorder.tick(con, D.replace(hour=18, minute=5), lambda: None, log=lambda *_: None)
    assert asked == [[(D - timedelta(days=1)).replace(hour=18), D.replace(hour=18)]]


def test_tick_takes_its_snapshots_even_when_the_official_report_fails(monkeypatch):
    con = store.connect(":memory:")
    monkeypatch.setattr(recorder, "plan_for", lambda lg: recorder.plan_from_slates(slates(), 2027))
    monkeypatch.setattr(recorder, "record", lambda con, lg, due, now, log: {"kind": due.kind, "period": due.period})

    def broken(*a, **k):
        raise RuntimeError("no report")
    monkeypatch.setattr(recorder.official, "sync", broken)
    out = recorder.tick(con, D.replace(hour=18), lambda: None, log=lambda *_: None)
    assert [o["kind"] for o in out] == [PRE_LOCK]
