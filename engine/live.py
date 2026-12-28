"""The injury inputs of a live run, fetched before it (the recorder stores its own afterwards). Read-only toward ESPN.

`gather()` reads ESPN's news for the players with something new (ours first) and, with the switch on, the newest official
injury report, and hands the run an `Injuries`:
- `tonight(day)` = the statuses for a lineup or an alert: news and official report (engine/injuries.InjuryTags);
- `news` = the news alone (engine/news_tags.NewsTags): add/drops, IR moves and trades read only this;
- `problems` = the sources that failed, in words. The run goes on with what is stored.

Early statuses: the rates were measured 45 minutes before a day's first tip. More than EARLY before it, teams still add
players during the day, so "not on his team's list" says nothing yet: such a player keeps the rate he has without the
report. The same holds when the last report read is older than STALE.
"""
from copy import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from core.league_settings import current
from engine import backfill as bf
from engine import official, recorder
from engine.availability import StreakTable
from engine.history import History
from engine.injuries import DayTags, InjuryTags
from engine.lineup import final_day, warm
from engine.news_tags import SITS, NewsTags
from engine.projection import Projection

EARLY = timedelta(minutes=75)           # the first re-check runs 45 minutes before the first tip
STALE = timedelta(hours=1)


@dataclass
class Injuries:
    now: datetime
    first_tip: datetime | None          # of the day the run is for
    news: NewsTags
    lineup: NewsTags                    # InjuryTags when the official report is read
    report_at: datetime | None = None   # stamp of the newest official report read
    problems: list[str] = field(default_factory=list)

    @property
    def early(self) -> bool:
        return self.first_tip is not None and self.now < self.first_tip - EARLY

    def tonight(self, day: str) -> dict[int, str]:
        tags = self.lineup.tonight(day, self.now)
        if isinstance(tags, DayTags) and (self.early or self.report_at is None or self.now - self.report_at > STALE):
            return DayTags(tags)
        return tags

    def status(self, player_id: int, day: str) -> tuple[str, str] | None:
        """(his status for the game on `day`, the source it comes from), None when nothing is reported."""
        tag = self.lineup.asof(day, self.now).get(player_id)
        if tag is None:
            return None
        listed = self.lineup.official.asof(day, self.now) if isinstance(self.lineup, InjuryTags) else {}
        return tag, "official report" if listed.get(player_id) == tag else "news"

    def ruled_out(self, player_id: int, days: list[str]) -> tuple[str, str] | None:
        """(day, status) of his first game among `days` that the official report has him OUT or DOUBTFUL for."""
        if isinstance(self.lineup, InjuryTags):
            for d in days:
                if (tag := self.lineup.official.asof(d, self.now).get(player_id)) in SITS:
                    return d, tag
        return None


def gather(con, league, now: datetime, first_tip: datetime | None, ours=(), report: bool = False, get=None,
           pause: float = official.PAUSE_S, log=print) -> Injuries:
    """Fetch, then read. `ours` = the player ids asked first; `report` = read the official report too (`get`: how it is
    downloaded, official.fetch unless given)."""
    problems = [p for p in (sync_news(con, league, now, ours),
                            sync_report(con, now, get, pause, log) if report else None) if p]
    return stored(con, now, first_tip, report, problems)


def stored(con, now: datetime, first_tip: datetime | None, report: bool = False, problems: list[str] | None = None) -> Injuries:
    """What the store says, nothing fetched."""
    return Injuries(now, first_tip, NewsTags.load(con), InjuryTags.load(con) if report else NewsTags.load(con),
                    last_report(con, now) if report else None, problems or [])


def rosters(league, win) -> tuple[object, object, str | None]:
    """(the league for the lineup, the league for roster moves, what went wrong): the same league, its teams' rosters as of
    the day each decision is about. From a night's first tip until its overnight rollover, ESPN shows a move made since
    then only in the next day's roster; read from today's, a run would propose it again. After the last tip both decisions
    are about the next day; while games are on, the lineup is still today's. `league` itself isn't changed."""
    today = league.scoringPeriodId
    period = win.target_period if win.target_period != today else today + 1 if win.phase == "games_live" else today
    if period == today:
        return league, league, None
    try:
        later = _on_day(league, period)
    except Exception as e:  # noqa: BLE001 - today's rosters are still worth a run
        return league, league, (f"The next day's rosters couldn't be read ({type(e).__name__}): a move made since tonight's first "
                                "tip may be proposed again.")
    return (later if period == win.target_period else league), later, None


def _on_day(league, period: int):
    from espn_api.basketball.player import Player
    raw = league.espn_request.league_get(params={"view": "mRoster", "scoringPeriodId": period})["teams"]
    entries = {t["id"]: t["roster"]["entries"] for t in raw}
    out, teams = copy(league), []
    for t in league.teams:
        t = copy(t)
        t.roster = [Player(e, league.year, league.pro_schedule) for e in entries[t.team_id]]
        teams.append(t)
    out.teams = teams
    return out


def our_team(league, me):
    """`me` in `league` (a copy has its own team objects)."""
    return next(t for t in league.teams if t.team_id == me.team_id)


def models(con, win) -> tuple[dict, str]:
    """(what every plan_live takes: history, warmed projection, absence table; the date of the window's day)."""
    s = current()
    hist = History.load(con, s.scoring)
    season = max(hist.seasons)
    table = StreakTable.fit(hist, tuple(x for x in hist.seasons if x < season), curve=s.absence_curve)
    days = {p: d for p, d in con.execute("SELECT period, date FROM periods WHERE season = ?", (season,))}
    day = days[win.target_period]
    model = warm(Projection(), hist, final_day(days, win.stats_final_through, day))
    return dict(hist=hist, model=model, table=table), day


def sync_news(con, league, now: datetime, ours=(), only_ours: bool = False) -> str | None:
    """ESPN's news for every followed player who has something newer than the store, `ours` first. Returns what went
    wrong."""
    try:
        first = set(ours)
        listed = sorted(bf.fetch_pool(league), key=lambda e: int(e["id"]) not in first)
        todo = recorder.news_targets(con, [e for e in listed if int(e["id"]) in first] if only_ours else listed)
    except Exception as e:  # noqa: BLE001 - the run goes on with the stored news
        return f"ESPN news: the player list failed ({type(e).__name__}). Used the news stored so far."
    failed: list[int] = []
    bf.sync_espn_news(con, league, todo, now, failed=failed)
    return f"ESPN news: {len(failed)} of {len(todo)} requests failed. Used the news stored so far for them." if failed else None


def last_report(con, now: datetime) -> datetime | None:
    """The stamp of the newest stored report online at `now`."""
    r = con.execute("SELECT MAX(report_at) FROM official_reports WHERE n_rows IS NOT NULL AND report_at <= ?",
                    ((now - official.LAG).isoformat(),)).fetchone()
    return datetime.fromisoformat(r[0]) if r and r[0] else None


def sync_report(con, now: datetime, get=None, pause: float = official.PAUSE_S, log=print,
                steps: int = official.STEPS_BACK) -> str | None:
    """The newest official report into the store. Returns what went wrong."""
    try:
        failed = official.sync(con, [official.latest_slot(now)], now, get=get or official.fetch, pause=pause, log=log,
                               steps=steps)["failed"]
    except Exception as e:  # noqa: BLE001 - the run goes on with the last report stored
        log(f"official injury report failed: {type(e).__name__}: {e}")
        failed = 1
    at = last_report(con, now)
    if not failed and at is not None and now - at <= STALE:
        return None
    return "The official injury report couldn't be read. " + (
        f"Used the one from {at:%a %H:%M}." if at is not None and now - at < timedelta(days=1) else "Went on without it.")


__all__ = ["Injuries", "gather", "stored", "models", "sync_news", "sync_report", "last_report", "EARLY", "STALE"]
