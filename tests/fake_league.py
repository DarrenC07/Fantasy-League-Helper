"""A small league for the live code: an in-memory store with two weeks of final games and an ESPN-like league object.

Three NBA games a day (teams 1-2 at 19:00, 3-4 at 21:00, 5-6 at 22:30). Every player scores the same FP in each game he
plays. Periods 1-14 are final; the target day is Monday Nov 16 2026 (period 15), the first day of matchup 3.
"""
import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS

from espn_api.basketball.constant import POSITION_MAP, PRO_TEAM_MAP

from core import league_settings as ls
from engine import store

DAY0, PAST, DAYS = date(2026, 11, 2), 14, 28
TARGET = PAST + 1
TIPS = {1: "19:00", 2: "19:00", 3: "21:00", 4: "21:00", 5: "22:30", 6: "22:30"}
GUARD, CENTER = (0, 11), (4, 11)        # ESPN slot ids: PG + UT, C + UT
SETTINGS = replace(ls.DEFAULT, scoring={"PTS": 1}, starter_slots=("PG", "C", "UT"), bench_slots=2, ir_slots=1,
                   playoff_teams=1, matchup_units={1: [1], 2: [2], 3: [3], 4: [4]}, regular_matchups=4, final_period=DAYS,
                   acq_limit=1.0, acq_per_period=True, roster_lock=ls.FIRST_TIP_LOCK,
                   lineup_lock="INDIVIDUAL_GAME")


def day(period: int) -> str:
    return (DAY0 + timedelta(days=period - 1)).isoformat()


def at(period: int, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day(period)}T{clock}")


def player(pid, name, nba, fp, slot="BE", elig=GUARD, tag="ACTIVE", missed=0):
    """`missed`: he sat his team's last `missed` games."""
    return NS(playerId=pid, name=name, nba=nba, fp=fp, lineupSlot=slot, eligibleSlots=[POSITION_MAP[i] for i in elig],
              elig=elig, injuryStatus=tag, missed=missed, proTeam=PRO_TEAM_MAP[nba], expected_return_date=None,
              schedule={str(p): {"team": "X", "date": at(p, TIPS[nba])} for p in range(1, DAYS + 1)}, stats={})


def team(team_id, name, roster, wins=1, losses=1):
    return NS(team_id=team_id, team_name=name, roster=roster, wins=wins, losses=losses, ties=0, points_for=1000.0)


SLOT_ID = {name: i for i, name in POSITION_MAP.items() if isinstance(i, int)}


class Requests:
    """The espn_request calls the live code makes. `news[pid]` = [(published ISO in UTC, headline)]; `rosters[period]` =
    {team id: players} where a later day's rosters differ from today's."""

    def __init__(self, league):
        self.league, self.news, self.asked, self.down, self.rosters = league, {}, [], set(), {}

    def get_player_news(self, pid):
        self.asked.append(pid)
        if "news" in self.down or pid in self.down:
            raise ConnectionError("news")
        return {"news": {"feed": [{"id": f"{pid}-{i}", "published": when, "headline": head, "story": ""}
                                  for i, (when, head) in enumerate(self.news.get(pid, []))]}}

    def league_get(self, params=None, headers=None, extend=""):
        view = params.get("view")
        if view == "mTeam":
            return {"teams": [{"id": t.team_id, "waiverRank": i, "transactionCounter": {"matchupAcquisitionTotals": {
                str(self.league.currentMatchupPeriod): self.league.used}}} for i, t in enumerate(self.league.teams, 1)]}
        if view == "mRoster":
            if "rosters" in self.down:
                raise ConnectionError("rosters")
            then = self.rosters.get(params["scoringPeriodId"], {})
            return {"teams": [{"id": t.team_id, "roster": {"entries": [
                {"lineupSlotId": SLOT_ID[p.lineupSlot], "playerPoolEntry": {"player": {
                    "id": p.playerId, "fullName": p.name, "defaultPositionId": 1, "eligibleSlots": list(p.elig),
                    "proTeamId": p.nba, "injuryStatus": p.injuryStatus, "stats": []}}}
                for p in then.get(t.team_id, t.roster)]}} for t in self.league.teams]}
        if view == "kona_player_info":
            if "pool" in self.down:
                raise ConnectionError("pool")
            owned = {p.playerId for t in self.league.teams for p in t.roster}
            return {"players": [
                {"id": p.playerId, "status": "ONTEAM" if p.playerId in owned else "FREEAGENT", "player": {
                    "fullName": p.name, "injuryStatus": p.injuryStatus, "proTeamId": p.nba,
                    "ownership": {"percentOwned": 50.0}, "lastNewsDate": self._last_news(p.playerId)}}
                for p in self.league.everyone]}
        if view == "mMatchup":
            return {"schedule": []}
        raise AssertionError(f"unexpected request {params}")

    def _last_news(self, pid):
        whens = [datetime.fromisoformat(w.replace("Z", "+00:00")).timestamp() * 1000 for w, _ in self.news.get(pid, [])]
        return max(whens, default=None)


def league(ours, theirs, free=(), period=TARGET, used=0):
    """The league object: team 10 "Team A" is us, team 20 "Team B" our opponent."""
    ls.activate(SETTINGS)
    lg = NS(scoringPeriodId=period, currentMatchupPeriod=(period - 1) // 7 + 1, year=2027, used=used,
            teams=[team(10, "Team A", list(ours)), team(20, "Team B", list(theirs))], _fm_settings=SETTINGS,
            matchup_ids={}, everyone=[*ours, *theirs, *free], player_map={})
    lg.pro_schedule = {t: {str(p): [{"id": p * 10 + (t + 1) // 2, "date": at(p, clock).timestamp() * 1000,
                                     "homeProTeamId": t - (t + 1) % 2, "awayProTeamId": t + t % 2,
                                     "statsOfficial": p < period}] for p in range(1, DAYS + 1)} for t, clock in TIPS.items()}
    lg.espn_request = Requests(lg)
    lg.player_info = lambda name=None, playerId=None, include_news=False: \
        next((p for p in lg.everyone if p.name == name), None) if name else \
        [NS(**{**vars(p), "stats": {}, "news": []}) for p in lg.everyone if p.playerId in playerId]
    lg.box_scores = lambda *a, **k: [NS(home_team=lg.teams[0], away_team=lg.teams[1], home_score=0.0, away_score=0.0)]
    return lg


def pool(free, waivers=()):
    """`moves.fetch_pool`'s rows for the free agents; `waivers` = {player id: clear time}."""
    clears = dict(waivers)
    return [(p, "WAIVERS" if p.playerId in clears else "FREEAGENT", clears.get(p.playerId)) for p in free]


def fill_store(con, players) -> None:
    """Two weeks of box scores for `players`, and the whole schedule."""
    store.save_scoring(con, {"PTS": 1.0}, at(1, "09:00"), SETTINGS.starter_slots)
    for per in range(1, DAYS + 1):
        con.execute("INSERT INTO periods VALUES (2027, ?, ?, 3)", (per, day(per)))
        for home in (1, 3, 5):
            con.execute("INSERT INTO nba_games VALUES (?, 2027, ?, ?, ?, ?, ?, NULL, NULL, ?, 2)",
                        (per * 10 + (home + 1) // 2, day(per), at(per, TIPS[home]).isoformat(), per, home, home + 1,
                         "STATUS_FINAL" if per <= PAST else "STATUS_SCHEDULED"))
    for p in players:
        add_player(con, p)


def add_player(con, p) -> None:
    """One player and his box scores."""
    con.execute("INSERT INTO players(player_id, name, norm_name, pro_team_id, eligible_slots) VALUES (?,?,?,?,?)",
                (p.playerId, p.name, p.name.lower(), p.nba, json.dumps(list(p.elig))))
    for per in range(1, PAST - p.missed + 1):
        con.execute("INSERT INTO player_games VALUES (?, ?, 2027, ?, ?, 30.0, 1, ?, NULL, NULL)",
                    (p.playerId, per * 10 + (p.nba + 1) // 2, per, p.nba, json.dumps({"PTS": p.fp})))


def official(con, stamp: datetime, rows, day_: str | None = None) -> None:
    """One stored official report: rows = (NBA team, player id or None, status)."""
    con.execute("INSERT OR REPLACE INTO official_reports VALUES (?, ?, ?)", (stamp.isoformat(), stamp.isoformat(), len(rows)))
    for team_id, pid, status in rows:
        con.execute("INSERT OR REPLACE INTO official_status VALUES (?, ?, ?, ?, ?, ?, '')",
                    (stamp.isoformat(), day_ or day(TARGET), team_id, f"P{pid}" if pid else "", pid, status))


def headline(con, pid: int, when: datetime, text: str) -> None:
    """One stored ESPN news item."""
    con.execute("INSERT INTO news(uid, source, player_id, published, date_only, headline) VALUES (?, 'ESPN', ?, ?, 0, ?)",
                (f"espn:{pid}:{when.isoformat()}", pid, when.isoformat(), text))


def no_games(con, lg, period: int) -> None:
    """A day off (the All-Star break): ESPN's scoring period exists, the store has no row for it."""
    con.execute("DELETE FROM periods WHERE period = ?", (period,))
    con.execute("DELETE FROM nba_games WHERE period = ?", (period,))
    for sched in lg.pro_schedule.values():
        sched.pop(str(period), None)
    for p in lg.everyone:
        p.schedule.pop(str(period), None)
