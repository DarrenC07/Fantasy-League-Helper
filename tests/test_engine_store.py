"""engine.store, engine.espn_parse and engine.news on synthetic ESPN payloads (no network)."""
import json
from datetime import datetime

from core.scoring import fantasy_points
from engine import espn_parse as ep
from engine import store
from engine.news import mark_duplicates, same_story

NOW = datetime(2026, 12, 18, 2, 0)


def game_stat(period, ext, mins, pts=20, gs=1.0, team=24, season=2027, split=5, source=0):
    return {"seasonId": season, "statSourceId": source, "statSplitTypeId": split, "scoringPeriodId": period,
            "externalId": str(ext), "proTeamId": team, "appliedTotal": 30.0,
            "stats": {"0": pts, "1": 1, "2": 2, "3": 5, "6": 8, "11": 2, "13": 8, "14": 15, "15": 3, "16": 4, "17": 1,
                      "18": 3, "19": 0.53, "40": mins, "41": gs}}


def entry(pid=1, name="Test Player", stats=(), status="ONTEAM", inj="ACTIVE", owned=90.0, team_id=3, **extra):
    return {"id": pid, "onTeamId": team_id if status == "ONTEAM" else 0, "status": status,
            "player": {"id": pid, "fullName": name, "proTeamId": 24, "defaultPositionId": 5,
                       "eligibleSlots": [4, 11, 12], "injuryStatus": inj, "injured": inj == "OUT",
                       "lastNewsDate": 1797480033000, "ownership": {"percentOwned": owned, "percentStarted": 80.0,
                                                                     "percentChange": 0.5},
                       "stats": list(stats), **extra}}


def test_schema_and_idempotent_upsert():
    con = store.connect(":memory:")
    rows = ep.game_rows(entry(stats=[game_stat(58, 401910123, 33.0), game_stat(56, 401910115, 0.0)]), NOW)
    assert store.upsert(con, "player_games", rows, ("player_id", "game_id")) == 2
    store.upsert(con, "player_games", rows, ("player_id", "game_id"))
    assert con.execute("SELECT COUNT(*) FROM player_games").fetchone()[0] == 2
    assert store.get_meta(con, "schema_version") == str(store.SCHEMA_VERSION)


def test_upsert_keep_column_holds_first_value():
    con = store.connect(":memory:")
    r = ep.player_row(entry(), NOW)
    store.upsert(con, "players", [r], ("player_id",), keep=("first_seen",))
    later = dict(r, first_seen=datetime(2027, 1, 5), last_seen=datetime(2027, 1, 5), name="Renamed Player")
    store.upsert(con, "players", [later], ("player_id",), keep=("first_seen",))
    row = con.execute("SELECT name, first_seen, last_seen FROM players").fetchone()
    assert row["name"] == "Renamed Player"
    assert row["first_seen"].startswith("2026-12-18") and row["last_seen"].startswith("2027-01-05")


def test_game_rows_keep_dnps_and_score_under_league_rules():
    e = entry(stats=[game_stat(58, 401910123, 33.0), game_stat(56, 401910115, 0.0, pts=0, gs=0.0),
                     game_stat(0, 2027, 33.0, split=0), game_stat(58, 401910123, 30.0, source=1)])
    rows = ep.game_rows(e, NOW)
    assert [r["game_id"] for r in rows] == [401910123, 401910115]       # season split and projection skipped
    played, dnp = rows
    assert played["minutes"] == 33.0 and played["started"] == 1 and dnp["minutes"] == 0.0 and dnp["started"] == 0
    assert "FG%" not in played["line"] and played["line"]["PTS"] == 20
    scoring = {"PTS": 1, "FGM": 2, "FGA": -1, "STL": 4}
    assert fantasy_points(played["line"], scoring) == 20 + 16 - 15 + 8


def test_status_row_reads_return_date_from_card_and_projection():
    proj = {"seasonId": 2027, "statSourceId": 1, "statSplitTypeId": 0, "scoringPeriodId": 0, "externalId": "2027",
            "stats": {"0": 1000.0, "42": 50.0}}
    e = entry(inj="OUT", stats=[proj])
    card = {"id": 1, "player": {"injuryDetails": {"expectedReturnDate": [2026, 12, 26], "outForSeason": False,
                                                  "type": "Ankle"}}}
    r = ep.status_row(e, 7, 2027, card, scoring={"PTS": 1.0})
    assert r["expected_return"] == "2026-12-26" and r["injury_type"] == "Ankle" and r["out_for_season"] is False
    assert r["proj_fpg"] == 20.0 and r["proj_gp"] == 50.0
    assert r["pct_owned"] == 90.0 and r["roster_status"] == "ONTEAM" and r["on_team_id"] == 3
    healthy = ep.status_row(entry(), 7, 2027)
    assert healthy["expected_return"] is None and healthy["out_for_season"] is None and healthy["proj_fpg"] is None


def test_status_changes_seed_then_diff():
    rows = [{"player_id": 1, "injury_status": "OUT", "expected_return": "2026-12-26"},
            {"player_id": 2, "injury_status": "ACTIVE", "expected_return": None},
            {"player_id": 3, "injury_status": "OUT", "expected_return": "2026-12-30"}]
    prev = {1: ("DAY_TO_DAY", None), 2: ("ACTIVE", None), 3: ("OUT", "2026-12-24")}
    ev = ep.status_changes(prev, rows, NOW)
    assert [(e["player_id"], e["old_status"], e["new_status"]) for e in ev] == [(1, "DAY_TO_DAY", "OUT"),
                                                                                 (3, "OUT", "OUT")]
    assert ep.status_changes({}, rows, NOW) == []          # first sight is not an event


def test_season_total_row():
    e = entry(stats=[{"seasonId": 2026, "statSourceId": 0, "statSplitTypeId": 0, "stats": {"0": 1500, "40": 2500,
                                                                                             "42": 70}}])
    r = ep.season_total_row(e, 2026)
    assert r["gp"] == 70 and r["minutes"] == 2500 and r["line"]["PTS"] == 1500
    assert ep.season_total_row(e, 2025) is None


def test_lineups_feed_matchups_standings():
    roster = {"teams": [{"id": 4, "roster": {"entries": [
        {"playerId": 1, "lineupSlotId": 11, "acquisitionDate": 1792627200000,
         "playerPoolEntry": {"appliedStatTotal": 57.0}},
        {"playerId": 2, "lineupSlotId": 12, "playerPoolEntry": {"appliedStatTotal": 0.0}}]}}]}
    lu = ep.lineup_rows(roster, 2027, 40)
    assert [(r["team_id"], r["player_id"], r["slot_id"]) for r in lu] == [(4, 1, 11), (4, 2, 12)]

    topics = [{"id": "t1", "date": 1797480033000, "targetId": 58, "messages": [
        {"id": "m1", "messageTypeId": 188, "targetId": 1, "for": 4, "from": 12, "to": 11},
        {"id": None, "messageTypeId": 178}]}]
    tx = ep.transaction_rows(topics, 2027)
    assert len(tx) == 1 and tx[0]["msg_id"] == "m1" and tx[0]["topic_period"] == 58 and tx[0]["to_id"] == 11

    sched = [{"id": 1, "matchupPeriodId": 9, "winner": "UNDECIDED", "playoffTierType": "NONE",
              "home": {"teamId": 4, "totalPoints": 900.0, "pointsByScoringPeriod": {"57": 120.0, "58": 130.5}},
              "away": {"teamId": 5, "totalPoints": 880.0, "pointsByScoringPeriod": {"57": 100.0}}},
             {"id": 2, "matchupPeriodId": 9, "home": {"teamId": 6, "totalPoints": 0}}]
    ms, pts = ep.matchup_rows(sched, 2027)
    assert len(ms) == 2 and ms[1]["away_id"] is None
    assert sorted((p["team_id"], p["period"], p["points"]) for p in pts) == [(4, 57, 120.0), (4, 58, 130.5),
                                                                            (5, 57, 100.0)]
    teams = [{"id": 4, "record": {"overall": {"wins": 9, "losses": 7, "ties": 0, "pointsFor": 9000.5}},
              "playoffSeed": 3, "waiverRank": 9, "transactionCounter": {"matchupAcquisitionTotals": {"9": 2}}}]
    st = ep.standing_rows(teams, 1, 9)
    assert st[0]["wins"] == 9 and st[0]["acq_used"] == 2 and st[0]["waiver_rank"] == 9


def test_scoreboard_and_pro_schedule():
    sb = {"events": [{"id": "401910068", "date": "2026-12-02T00:00Z", "season": {"year": 2027, "type": 2},
                      "competitions": [{"status": {"type": {"name": "STATUS_FINAL"}}, "competitors": [
                          {"team": {"id": "5"}, "homeAway": "home", "score": "107"},
                          {"team": {"id": "11"}, "homeAway": "away", "score": "124"}]}]}]}
    (g,) = ep.scoreboard_rows(sb)
    assert g["game_id"] == 401910068 and g["home_id"] == 5 and g["away_score"] == 124 and g["status"] == "STATUS_FINAL"
    assert g["tip"] == ep.utc_to_local("2026-12-02T00:00Z")

    ps = {11: {"2": [{"id": 401909839, "date": 1792627200000, "homeProTeamId": 3, "awayProTeamId": 11}]},
          3: {"2": [{"id": 401909839, "date": 1792627200000, "homeProTeamId": 3, "awayProTeamId": 11}]}}
    games, periods = ep.pro_schedule_rows(ps, 2027)
    assert len(games) == 1 and games[0]["home_id"] == 3 and games[0]["period"] == 2
    assert periods == [{"season": 2027, "period": 2, "date": games[0]["date"], "n_games": 1}]


def test_news_rows_props_and_names():
    payload = {"news": {"feed": [{"id": 54409846, "published": "2026-12-17T16:24:32Z", "headline": "Scores 27",
                                  "story": "<p>He scored 27 points. " + "Long text. " * 80 + "</p>"}]},
               "bets": [{"type": "total-points", "provider": {"name": "Book"}, "odds": {"over": -110}}]}
    (n,) = ep.espn_news_rows(payload, 1, "Test Player", NOW)
    assert n["uid"] == "espn:54409846" and len(n["summary"]) <= ep.SUMMARY_CHARS and "<p>" not in n["summary"]
    (p,) = ep.prop_rows(payload, 1, NOW)
    assert p["prop_type"] == "total-points" and p["provider"] == "Book"
    assert ep.norm_name("Nikola Jokić") == "nikola jokic" and ep.norm_name("Jaren Jackson Jr.") == "jaren jackson"
    web = [{"uid": "rotowire:1", "source": "RotoWire", "player": "Jaren Jackson Jr.", "published": "2026-12-17T10:00:00",
            "headline": "Out Friday", "summary": "Ruled out.", "date_only": False, "seen_at": "2026-12-17T10:05:00"},
           {"uid": "nbc:x", "source": "NBC", "player": "Dup Name", "published": "2026-12-17T10:00:00",
            "headline": "h", "summary": "s"}]
    rows = ep.web_news_rows(web, {"jaren jackson": 42, "dup name": None}, NOW)
    assert rows[0]["player_id"] == 42 and rows[1]["player_id"] is None


def test_mark_duplicates_across_sources_only():
    con = store.connect(":memory:")
    base = {"player_id": 1, "player_name": "Test Player", "date_only": False, "first_seen": NOW, "dup_of": None}
    store.insert_ignore(con, "news", [
        dict(base, uid="espn:1", source="ESPN", published=datetime(2026, 12, 17, 10), headline="Player out Friday",
             summary="Test Player (ankle) is out Friday against Boston."),
        dict(base, uid="rotowire:9", source="RotoWire", published=datetime(2026, 12, 17, 11),
             headline="Ruled out Friday", summary="Test Player (ankle) has been ruled out Friday against Boston."),
        dict(base, uid="espn:2", source="ESPN", published=datetime(2026, 12, 17, 12), headline="Player out Friday",
             summary="Test Player (ankle) is out Friday against Boston."),
        dict(base, uid="nbc:z", source="NBC", published=datetime(2026, 12, 19, 10), headline="Returns Sunday",
             summary="He is available Sunday.")])
    assert mark_duplicates(con) == 1
    dups = dict(con.execute("SELECT uid, dup_of FROM news").fetchall())
    assert dups == {"espn:1": None, "rotowire:9": "espn:1", "espn:2": None, "nbc:z": None}
    assert mark_duplicates(con) == 0
    a = {"published": NOW, "date_only": False, "headline": "questionable", "summary": "x"}
    b = {"published": NOW, "date_only": False, "headline": "ruled out", "summary": "x"}
    assert not same_story(a, b)


def test_older_seasons_from_public_endpoint(monkeypatch):
    from engine import backfill as bf
    monkeypatch.setattr(bf, "PAUSE_S", 0)
    seen = []

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"players": [entry(stats=[game_stat(10, 401705759, 31.0, season=2025),
                                             {"seasonId": 2025, "statSourceId": 0, "statSplitTypeId": 0,
                                              "stats": {"42": 70, "40": 2575}}])]}

    def get(url, headers):
        seen.append((url, json.loads(headers["x-fantasy-filter"])))
        assert "Cookie" not in headers
        return Resp()
    cards = bf.fetch_public_cards(2025, [1], get=get)
    assert "/seasons/2025/" in seen[0][0] and seen[0][1]["players"]["filterIds"]["value"] == [1]
    rows = ep.game_rows(cards[0], NOW)
    assert rows[0]["season"] == 2025 and ep.season_total_row(cards[0], 2025)["gp"] == 70


def test_json_columns_round_trip():
    con = store.connect(":memory:")
    store.upsert(con, "players", [ep.player_row(entry(), NOW)], ("player_id",))
    assert json.loads(con.execute("SELECT eligible_slots FROM players").fetchone()[0]) == [4, 11, 12]


def test_odds_rows_read_pregame_lines_only():
    ev = lambda gid, odds: {"id": str(gid), "competitions": [{"odds": odds}]}
    j = {"events": [ev(1, [{"provider": {"name": "DraftKings"}, "details": "ATL -4.5", "overUnder": 219.5,
                             "spread": -4.5,
                             "pointSpread": {"home": {"close": {"line": "-4.5", "odds": "-104"}}},
                             "moneyline": {"home": {"close": {"odds": "-166"}}, "away": {"close": {"odds": "+139"}}}}]),
                    ev(2, [])]}
    (r,) = ep.odds_rows(j, NOW)
    assert (r["game_id"], r["home_spread"], r["over_under"], r["home_ml"], r["away_ml"]) == (1, -4.5, 219.5, -166, 139)
    con = store.connect(":memory:")
    assert store.upsert(con, "game_odds", [r], ("game_id", "fetched_at", "provider")) == 1
