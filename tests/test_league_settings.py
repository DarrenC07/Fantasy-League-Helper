"""LeagueSettings from synthetic ESPN payloads: the code follows the league, not hardcoded rules."""
from datetime import datetime
from types import SimpleNamespace

import pytest

from agents.formatting import top_streams_lines
from agents.league_watcher import top_n_counts
from agents.lineup_optimizer import Candidate, optimize
from agents.trade_analyst import Context, trade_how
from agents.waiver_scout import Replacement
from core import league_settings as ls
from core.espn_client import find_team
from core.scoring import fantasy_points


def item(stat_id, points, **kw):
    return {"statId": stat_id, "points": points, "pointsOverrides": {}, **kw}


# A 10-team points league like ESPN's standard: 10 starters (7 positions + 3 UT), 4 bench, 3 IR.
POINTS_LEAGUE = {
    "name": "Test League", "size": 10,
    "scoringSettings": {"scoringItems": [
        item(11, -2.0), item(14, -1.0), item(16, -1.0), item(0, 1.0), item(6, 1.0), item(15, 1.0),
        item(17, 1.0), item(3, 2.0), item(13, 2.0), item(1, 4.0), item(2, 4.0)]},
    "rosterSettings": {"lineupSlotCounts": {"0": 1, "1": 1, "2": 1, "3": 1, "4": 1, "5": 1, "6": 1, "7": 0,
                                            "8": 0, "9": 0, "10": 0, "11": 3, "12": 4, "13": 3, "14": 0},
                       "rosterLocktimeType": "FIRSTGAME_SCORINGPERIOD", "lineupLocktimeType": "INDIVIDUAL_GAME"},
    "tradeSettings": {"deadlineDate": int(datetime(2027, 2, 22, 12, 0).timestamp() * 1000), "revisionHours": 0,
                      "vetoVotesRequired": 0},
    "acquisitionSettings": {"matchupAcquisitionLimit": 1.0, "matchupLimitPerScoringPeriod": True},
    "scheduleSettings": {"playoffTeamCount": 8, "matchupPeriodCount": 18,
                         "matchupPeriods": {"1": [1], "2": [2], "19": [21], "20": [22, 23]}},
}

# A different league: other scoring (OREB/DREB split, no FGA penalty, 3PM +3), 2 C slots + 2 UT,
# 2 bench, 1 IR, no trade deadline, 6 playoff teams, a flat 4 acquisitions per matchup, 2-day trade review.
OTHER_LEAGUE = {
    "name": "Other League", "size": 12,
    "scoringSettings": {"scoringItems": [item(0, 1.0), item(4, 2.0), item(5, 1.0), item(3, 1.5), item(17, 3.0),
                                         item(2, 3.0), item(1, 3.0), item(11, -1.0)]},
    "rosterSettings": {"lineupSlotCounts": {"0": 1, "1": 1, "2": 1, "3": 1, "4": 2, "11": 2, "12": 2, "13": 1}},
    "tradeSettings": {"revisionHours": 48, "vetoVotesRequired": 4},
    "acquisitionSettings": {"matchupAcquisitionLimit": 4.0, "matchupLimitPerScoringPeriod": False},
    "scheduleSettings": {"playoffTeamCount": 6, "matchupPeriodCount": 20, "matchupPeriods": {"1": [1]}},
}

LINE = {"PTS": 20, "FGM": 8, "FGA": 15, "FTM": 2, "FTA": 3, "3PM": 2, "OREB": 2, "DREB": 6, "REB": 8,
        "AST": 5, "STL": 1, "BLK": 1, "TO": 3}


def test_points_league_from_payload():
    s = ls.from_payload(POINTS_LEAGUE, {"finalScoringPeriod": 167}, {"weekly_top_n_bonus": 5})
    assert s.scoring == {"TO": -2, "FGA": -1, "FTA": -1, "PTS": 1, "REB": 1, "FTM": 1, "3PM": 1, "AST": 2,
                         "FGM": 2, "BLK": 4, "STL": 4}
    assert s.scoring == ls.DEFAULT.scoring           # this is ESPN's standard points scoring
    assert s.starter_slots == ("PG", "SG", "SF", "PF", "C", "G", "F", "UT", "UT", "UT")
    assert (s.bench_slots, s.ir_slots, s.active_cap) == (4, 3, 14)
    assert s.trade_deadline == datetime(2027, 2, 22, 12, 0) and s.deadline_text == "Feb 22 2027"
    assert s.trades_immediate and s.playoff_teams == 8
    assert (s.acq_limit, s.acq_per_period) == (1.0, True)
    assert s.matchup_units[20] == [22, 23] and s.playoff_from == 19 and s.final_period == 167
    assert s.top_n_bonus == 5 and s.timezone == "US/Eastern" and s.tz_label == "ET"
    assert s.fantasy_points(LINE) == 20 + 16 - 15 + 2 - 3 + 2 + 8 + 10 + 4 + 4 - 6


def test_other_league_from_payload():
    s = ls.from_payload(OTHER_LEAGUE, local={"timezone": "US/Pacific"})
    assert s.scoring == {"PTS": 1, "OREB": 2, "DREB": 1, "AST": 1.5, "3PM": 3, "STL": 3, "BLK": 3, "TO": -1}
    assert s.starter_slots == ("PG", "SG", "SF", "PF", "C", "C", "UT", "UT")
    assert (s.bench_slots, s.ir_slots, s.active_cap) == (2, 1, 10)
    assert s.trade_deadline is None and s.before_deadline(datetime(2030, 1, 1))
    assert not s.trades_immediate and s.playoff_teams == 6
    assert (s.acq_limit, s.acq_per_period) == (4.0, False)
    assert s.top_n_bonus == 0 and s.tz_label == "PT"
    assert s.fantasy_points(LINE) == 20 + 4 + 6 + 7.5 + 6 + 3 + 3 - 3


def test_the_two_locks_are_read_from_espn():
    s = ls.from_payload(POINTS_LEAGUE)
    assert (s.roster_lock, s.lineup_lock) == ("FIRSTGAME_SCORINGPERIOD", "INDIVIDUAL_GAME")
    assert s.rosters_lock_at_first_tip
    other = ls.from_payload({**POINTS_LEAGUE, "rosterSettings": {"rosterLocktimeType": "INDIVIDUAL_GAME"}})
    assert other.roster_lock == "INDIVIDUAL_GAME" and not other.rosters_lock_at_first_tip
    assert not ls.from_payload(OTHER_LEAGUE).rosters_lock_at_first_tip and not ls.DEFAULT.rosters_lock_at_first_tip


def test_unlimited_acquisitions_and_unknown_stats():
    s = ls.from_payload({"acquisitionSettings": {"matchupAcquisitionLimit": -1},
                         "scoringSettings": {"scoringItems": [item(999, 1.0), item(0, 1.0, pointsOverrides={"16": 2})]}})
    assert s.acq_limit is None
    assert s.scoring == {"stat_999": 1.0, "PTS": 1.0}
    assert any("999" in n for n in s.notes) and any("overrides" in n for n in s.notes)


def test_agents_follow_the_active_league():
    other = ls.activate(ls.from_payload(OTHER_LEAGUE))
    # scoring
    assert fantasy_points(LINE) == other.fantasy_points(LINE)
    # lineup slots: two centers can both start; no G/F slots exist
    cands = [Candidate("C1", {"C", "UT"}, 40, "BE"), Candidate("C2", {"C", "UT"}, 35, "BE"),
             Candidate("C3", {"C", "UT"}, 30, "BE"), Candidate("G1", {"PG", "G", "UT"}, 20, "BE")]
    best = optimize(cands)
    assert {best.starters[n] for n in ("C1", "C2")} == {"C"} and best.starters["G1"] in ("PG", "UT")
    assert best.projected == 125
    # trade context cap = starters + bench; trade text = review period, no deadline
    assert Context({}, [], {}, Replacement()).cap == 10
    assert "48-hour review period (4 veto votes block one)" in trade_how() and "Deadline" not in trade_how()
    # no weekly bonus: no top-N counts, no cutoff line
    assert top_n_counts({1: {1: 100, 2: 90, 3: 80}}) == {}
    rep = SimpleNamespace(top_streams=[], worth=[])
    assert top_streams_lines(rep, SimpleNamespace(ranked=[1] * 12, my_rank=2, cutoff_gap=5.0)) == []


def test_load_local(tmp_path):
    assert ls.load_local(tmp_path / "missing.toml") == {}
    f = tmp_path / "league.toml"
    f.write_text('weekly_top_n_bonus = 3\ntimezone = "US/Central"\n', encoding="utf-8")
    s = ls.from_payload(POINTS_LEAGUE, local=ls.load_local(f))
    assert (s.top_n_bonus, s.tz_label) == (3, "CT")


def test_post_switches_are_off_until_league_toml_says_so(tmp_path):
    names = ("engine_posts", "official_report", "absence_curve", "engine_sections")
    off = ls.from_payload(POINTS_LEAGUE)
    assert [getattr(off, n) for n in names] == [False] * 4 == [getattr(ls.DEFAULT, n) for n in names]
    f = tmp_path / "league.toml"
    f.write_text("engine_posts = true\nofficial_report = false\nabsence_curve = true\nengine_sections = true\n", encoding="utf-8")
    on = ls.from_payload(POINTS_LEAGUE, local=ls.load_local(f))
    assert [getattr(on, n) for n in names] == [True, False, True, True]


@pytest.mark.parametrize("text", ['"false"', '"true"', "1"])
def test_a_switch_is_only_on_for_a_real_true(tmp_path, text):
    f = tmp_path / "league.toml"
    f.write_text(f"engine_posts = {text}\n", encoding="utf-8")
    assert ls.from_payload(POINTS_LEAGUE, local=ls.load_local(f)).engine_posts is False


def test_the_example_file_lists_every_switch_off():
    example = ls.load_local(ls.ROOT / "league.example.toml")
    assert {n: example.get(n) for n in ("engine_posts", "official_report", "absence_curve", "engine_sections")} == {
        "engine_posts": False, "official_report": False, "absence_curve": False, "engine_sections": False}


LOGIN = "{ABCDEF01-2345-6789-ABCD-EF0123456789}"


def team(tid, *owners):
    return SimpleNamespace(team_id=tid, team_name=f"Team {tid}", owners=[{"id": o} for o in owners])


def test_find_team_by_swid_or_override():
    teams = [team(1, "{11111111-1111-1111-1111-111111111111}"), team(2, LOGIN.lower()), team(3)]
    assert find_team(teams, LOGIN).team_id == 2                 # braces and case don't matter
    assert find_team(teams, LOGIN, team_id=3).team_id == 3      # ESPN_TEAM_ID wins
    with pytest.raises(LookupError, match="not a team"):
        find_team(teams, LOGIN, team_id=9)
    with pytest.raises(LookupError, match="No team"):
        find_team(teams, "{00000000-0000-0000-0000-000000000000}")
    with pytest.raises(LookupError, match="owns 2 teams"):
        find_team(teams + [team(4, LOGIN)], LOGIN)
