"""League settings, built once per run from ESPN, plus the few options ESPN doesn't expose (league.toml).

Every agent reads league rules from here instead of hardcoding them:
- scoring: points per stat, from `scoringSettings.scoringItems` (ESPN stat ids mapped to the stat
  abbreviations espn-api uses in player stat lines: PTS, FGM, STL, ...);
- lineup: starting slots and their counts, bench size and IR slots, from `rosterSettings.lineupSlotCounts`
  (active cap = starters + bench; IR slots are extra);
- trade deadline (`tradeSettings.deadlineDate`), playoff team count (`scheduleSettings.playoffTeamCount`);
- acquisition limit (`acquisitionSettings.matchupAcquisitionLimit`, optionally per scoring period);
- the two locks (`rosterSettings`): `rosterLocktimeType` for adds, drops, IR moves and trades, `lineupLocktimeType` for
  who starts (core/timing.py says what they mean for a decision);
- the matchup calendar's inputs (`scheduleSettings.matchupPeriods`, `status.finalScoringPeriod`).

League options ESPN doesn't expose live in an optional, gitignored `league.toml` (see league.example.toml):
- `weekly_top_n_bonus`: a league point for finishing in the top N of weekly points (0 = off, the default);
- `timezone`: the zone report times are shown in and the alert hours use (default US/Eastern);
- `engine_posts`, `official_report`, `absence_curve`, `engine_sections`: the switches of the rebuilt engine's posts (engine/report.py),
  all off by default. Only a real `true` turns one on.

`activate()` makes one LeagueSettings the run's current settings (`current()`). Pure helpers such as
`core.scoring.fantasy_points` read `current()`. Without an activated league (unit tests), `current()` is
DEFAULT: ESPN's standard head-to-head points league.
"""
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from espn_api.basketball.constant import POSITION_MAP, STATS_MAP

from core.config import ROOT

LOCAL_FILE = ROOT / "league.toml"
DEFAULT_TZ = "US/Eastern"
FIRST_TIP_LOCK = "FIRSTGAME_SCORINGPERIOD"     # rosterLocktimeType: everyone, at the day's first tip
# Slots that are not starting slots: bench, IR, and ESPN's unused placeholders.
NON_STARTER = {"BE", "IR", "", "Rookie"}
TZ_LABELS = {"US/Eastern": "ET", "America/New_York": "ET", "US/Central": "CT", "America/Chicago": "CT",
             "US/Mountain": "MT", "America/Denver": "MT", "US/Pacific": "PT", "America/Los_Angeles": "PT"}


@dataclass(frozen=True)
class LeagueSettings:
    name: str = ""
    size: int = 0
    scoring: dict[str, float] = field(default_factory=dict)   # stat abbreviation -> points
    starter_slots: tuple[str, ...] = ()                       # one entry per starting slot, ESPN order
    bench_slots: int = 0
    ir_slots: int = 0
    roster_lock: str = ""                                     # rosterSettings.rosterLocktimeType
    lineup_lock: str = ""                                     # rosterSettings.lineupLocktimeType
    trade_deadline: datetime | None = None                    # local time, like every other time here
    trade_review_hours: int = 0                               # tradeSettings.revisionHours
    trade_veto_votes: int = 0                                 # tradeSettings.vetoVotesRequired
    playoff_teams: int = 0
    acq_limit: float | None = None                            # None = no matchup limit
    acq_per_period: bool = False                              # limit is per scoring period (x matchup days)
    matchup_units: dict[int, list[int]] = field(default_factory=dict)  # scheduleSettings.matchupPeriods
    regular_matchups: int = 0                                 # scheduleSettings.matchupPeriodCount
    final_period: int | None = None                           # status.finalScoringPeriod
    top_n_bonus: int = 0                                      # league.toml: weekly top-N bonus point (0 = off)
    timezone: str = DEFAULT_TZ                                # league.toml
    engine_posts: bool = False                                # league.toml: reports and posts from the engine
    official_report: bool = False                             # league.toml: its lineups and alerts read the NBA's report
    absence_curve: bool = False                               # league.toml: its P(plays) for days ahead uses the curve
    engine_sections: bool = False                             # league.toml: matchup score, news and league section from it too
    notes: tuple[str, ...] = ()                               # anything read but not modelled

    @property
    def active_cap(self) -> int:
        """Players a team can have outside IR: starters + bench."""
        return len(self.starter_slots) + self.bench_slots

    @property
    def rosters_lock_at_first_tip(self) -> bool:
        """After the day's first tip, an add, drop, IR move or trade counts from the next game day only."""
        return self.roster_lock == FIRST_TIP_LOCK

    @property
    def playoff_from(self) -> int | None:
        """First playoff matchup id."""
        return self.regular_matchups + 1 if self.regular_matchups else None

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def tz_label(self) -> str:
        """Short label for report times ("ET")."""
        return TZ_LABELS.get(self.timezone) or datetime.now(self.tz).strftime("%Z") or self.timezone

    @property
    def deadline_text(self) -> str:
        return f"{self.trade_deadline:%b} {self.trade_deadline.day} {self.trade_deadline:%Y}" \
            if self.trade_deadline else "no deadline"

    @property
    def trades_immediate(self) -> bool:
        return not self.trade_review_hours and not self.trade_veto_votes

    def before_deadline(self, when: datetime) -> bool:
        return self.trade_deadline is None or when <= self.trade_deadline

    def fantasy_points(self, stats: dict | None) -> float | None:
        if not stats:
            return None
        return sum(w * float(stats.get(stat, 0) or 0) for stat, w in self.scoring.items())


# ESPN's standard head-to-head points league (the defaults a new ESPN points league starts with).
DEFAULT = LeagueSettings(
    name="ESPN standard points league", size=10,
    scoring={"PTS": 1, "FGM": 2, "FGA": -1, "FTM": 1, "FTA": -1, "3PM": 1, "REB": 1, "AST": 2,
             "STL": 4, "BLK": 4, "TO": -2},
    starter_slots=("PG", "SG", "SF", "PF", "C", "G", "F", "UT", "UT", "UT"), bench_slots=3, ir_slots=1,
    playoff_teams=4, acq_limit=None)


# ---------------- building from ESPN payloads (pure) ----------------

def parse_scoring(items: list[dict]) -> tuple[dict[str, float], list[str]]:
    """scoringItems -> {stat abbreviation: points}. Per-slot overrides and unknown stat ids go to notes."""
    out, notes = {}, []
    for it in items:
        sid = str(it.get("statId"))
        name = STATS_MAP.get(sid) or f"stat_{sid}"
        if sid not in STATS_MAP:
            notes.append(f"scoring stat id {sid} is unknown to espn-api; it never appears in stat lines")
        if it.get("pointsOverrides"):
            notes.append(f"{name}: per-slot point overrides ignored ({it['pointsOverrides']})")
        out[name] = out.get(name, 0.0) + float(it.get("points", 0.0))
    return out, notes


def parse_slots(counts: dict) -> tuple[tuple[str, ...], int, int]:
    """lineupSlotCounts ({slot id: count}) -> (starter slots, bench count, IR count)."""
    starters, bench, ir = [], 0, 0
    for sid, n in sorted(((int(k), int(v)) for k, v in counts.items())):
        name = POSITION_MAP.get(sid, str(sid))
        if name == "BE":
            bench += n
        elif name == "IR":
            ir += n
        elif name not in NON_STARTER:
            starters += [name] * n
    return tuple(starters), bench, ir


def from_payload(settings: dict, status: dict | None = None, local: dict | None = None) -> LeagueSettings:
    """Build from ESPN's league `settings` object (mSettings view) and `status` (mStatus), plus league.toml."""
    local = local or {}
    scoring, notes = parse_scoring(settings.get("scoringSettings", {}).get("scoringItems", []))
    rosters = settings.get("rosterSettings", {})
    starters, bench, ir = parse_slots(rosters.get("lineupSlotCounts", {}))
    trade = settings.get("tradeSettings", {})
    dl = trade.get("deadlineDate")
    acq = settings.get("acquisitionSettings", {})
    limit = acq.get("matchupAcquisitionLimit")
    sched = settings.get("scheduleSettings", {})
    final = (status or {}).get("finalScoringPeriod")
    return LeagueSettings(
        name=settings.get("name", ""), size=int(settings.get("size", 0) or 0),
        scoring=scoring, starter_slots=starters, bench_slots=bench, ir_slots=ir,
        roster_lock=str(rosters.get("rosterLocktimeType") or ""), lineup_lock=str(rosters.get("lineupLocktimeType") or ""),
        trade_deadline=datetime.fromtimestamp(dl / 1000) if dl else None,
        trade_review_hours=int(trade.get("revisionHours", 0) or 0),
        trade_veto_votes=max(0, int(trade.get("vetoVotesRequired", 0) or 0)),
        playoff_teams=int(sched.get("playoffTeamCount", 0) or 0),
        acq_limit=None if limit is None or limit < 0 else float(limit),
        acq_per_period=bool(acq.get("matchupLimitPerScoringPeriod")),
        matchup_units={int(m): [int(u) for u in us] for m, us in sched.get("matchupPeriods", {}).items()},
        regular_matchups=int(sched.get("matchupPeriodCount", 0) or 0),
        final_period=int(final) if final else None,
        top_n_bonus=int(local.get("weekly_top_n_bonus", 0) or 0),
        timezone=str(local.get("timezone", DEFAULT_TZ)),
        **{name: local.get(name) is True for name in ("engine_posts", "official_report", "absence_curve", "engine_sections")},
        notes=tuple(notes))


def load_local(path: Path = LOCAL_FILE) -> dict:
    """league.toml as a dict ({} when the file doesn't exist)."""
    if not path.exists():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def from_league(league, local_path: Path = LOCAL_FILE) -> LeagueSettings:
    """Read the live league once (cached on the League object). Same request as the matchup calendar."""
    cached = getattr(league, "_fm_settings", None)
    if cached is not None:
        return cached
    d = league.espn_request.league_get(params={"view": ["mSettings", "mStatus"]})
    s = from_payload(d["settings"], d.get("status"), load_local(local_path))
    league._fm_settings = s
    return s


# ---------------- the run's current settings ----------------

_ACTIVE: LeagueSettings | None = None


def activate(s: LeagueSettings) -> LeagueSettings:
    global _ACTIVE
    _ACTIVE = s
    return s


def deactivate() -> None:
    global _ACTIVE
    _ACTIVE = None


def current() -> LeagueSettings:
    return _ACTIVE or DEFAULT


def tz_label() -> str:
    """Label for times in reports and messages (\"ET\")."""
    return current().tz_label


__all__ = ["LeagueSettings", "DEFAULT", "from_payload", "from_league", "load_local", "activate", "deactivate",
           "current", "tz_label"]
