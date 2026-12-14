"""News -> projection adjustments. Pure math, no ESPN calls (agents/adjustments.py wires it).

Three adjustments, all applied to the scout's `Asset` so every number built from it moves together
(scout ros_value and `Replacement`, the trade analyst's raw / VOR / lineup gain, IR options):

1. **Availability** (rest-of-season only): the share of remaining games he is likely to play.
     this  = GP / team games played (this season)
     last  = GP / 82 last season (floored at LAST_FLOOR: one lost season, e.g. an ACL, is one injury)
     w     = team_games / (team_games + PRIOR_TEAM_GAMES)       (this season counts more as games pile up;
                                                                 PRIOR_TEAM_GAMES = 41: half weight at mid-season)
     rate  = max(FLOOR, w * this + (1 - w) * last)              (no last season: DEFAULT_LAST)
   The current status weight (DTD x0.75, OUT = 0) is already in the asset's per-game value, so
   availability shown = rate x STATUS_WEIGHT. FLOOR keeps one missed week from sinking a healthy player.
   Applied to periods after this matchup only: this matchup's games are known (status + schedule).
   Value over replacement uses it on the margin only: when he sits, a bench / replacement player fills the
   slot, so VOR = availability x (his healthy ROS - replacement), not his discounted ROS - replacement.
   (Without this, a 35 FP/G player back from one long injury fell "below replacement" and became the
   scout's free drop for a one-game stream: seen in a live check with Evan Mobley.)

2. **Role multiplier** (temporary, with an expiry): the newest role news (will start / to the bench /
   minutes restriction / traded) sets a per-game FP multiplier until an expiry day. The size always
   comes from his game log, never from news alone: games since the news vs his form before it
   (shrunk toward 1 with few games). With no game since the news yet, a minutes proxy from his own
   log (high- or low-minute games), at half weight. A trade with no game since gets no multiplier.

3. **Rest pattern**: back-to-back second nights he sat after playing the first night, from his game
   log, plus "(rest)" news items. A sit counts only when it was a ONE-game absence (played the first night
   AND his team's next game): a missed second night that starts an injury absence is not rest. Needs log
   evidence (2+ sits, or 1 sit and a rest item). Future back-to-back second nights are weighted by
   (1 - sit chance). His team's past game days come from his own stat splits (they include DNP days), so a
   traded player is checked against the schedule he actually had.
"""
import re
import statistics
from dataclasses import dataclass, field
from datetime import date, timedelta

from .consistency import Game

PRIOR_TEAM_GAMES = 41.0
LAST_SEASON_GAMES = 82
LAST_FLOOR = 0.5
DEFAULT_LAST = 0.85      # no NBA games last season (rookie, overseas): a typical healthy rate
FLOOR = 0.70
MOVED = 0.10             # report players whose ROS value moved more than this

ROLE_DAYS = {"start": 7, "bench": 14, "minutes": 10, "trade": 21}
ROLE_CLAMP = (0.5, 1.5)
ROLE_MIN_EFFECT = 0.03   # smaller multipliers are noise: not applied
PROXY_MIN_GAMES = 6

ROLE_KIND = [
    ("minutes", r"minutes (restriction|limit)|limited minutes|on a (strict )?minutes"),
    ("bench", r"won'?t start|will not start|(move|moved|moving|demoted|relegated) to the bench|"
              r"will come off the bench|(lose|lost|losing) (his )?starting|bench role"),
    ("start", r"will start|(enter|join|move into|moved into|rejoin)s? the starting lineup|"
              r"start(s|ing)? in place of|draws? the start|in the starting (lineup|five)"),
    ("trade", r"\b(traded|acquired (by|from)|dealt to)\b"),
]
REST = re.compile(r"\(rest\)|\brest(ing|ed)?\b(?! of)|load management|second (night|leg|game) of (a|the) "
                  r"back-to-back|(sit|sits|sat|sitting) out .{0,30}back-to-back", re.IGNORECASE)
UNTIL = re.compile(r"\b(until|through|for at least|for the next)\b", re.IGNORECASE)


# ---------------- 1. availability ----------------

@dataclass
class Availability:
    rate: float                 # applied to ROS games (after the floor)
    this: float | None          # GP / team games this season
    last: float | None          # GP / 82 last season (before LAST_FLOOR)
    w: float                    # weight on this season
    gp: int
    team_games: int
    last_gp: int | None
    status_weight: float = 1.0

    @property
    def shown(self) -> float:
        """What the report prints: rate x current status weight."""
        return self.rate * self.status_weight

    def text(self) -> str:
        last = "no NBA games last season" if self.last_gp is None else f"{self.last_gp}/{LAST_SEASON_GAMES} last season"
        st = f" x status {self.status_weight:.2f}" if self.status_weight != 1.0 else ""
        floor = " (floor)" if self.rate == FLOOR else ""
        return (f"availability {self.shown:.0%}{floor}: {self.gp}/{self.team_games} games this season, {last}{st}")


def availability(gp: int, team_games: int, last_gp: int | None, status_weight: float = 1.0) -> Availability:
    this = min(1.0, gp / team_games) if team_games > 0 else None
    last = min(1.0, last_gp / LAST_SEASON_GAMES) if last_gp is not None else None
    prior = max(LAST_FLOOR, last) if last is not None else DEFAULT_LAST
    w = team_games / (team_games + PRIOR_TEAM_GAMES) if this is not None else 0.0
    raw = w * (this or 0.0) + (1 - w) * prior
    rate = round(min(1.0, max(FLOOR, raw)), 4)
    return Availability(rate, this, last, w, gp, team_games, last_gp, status_weight)


def team_games_through(team_periods: set[int], through: int) -> int:
    return sum(1 for p in team_periods if p <= through)


# ---------------- 2. role multiplier ----------------

def about_player(name: str, headline: str, story: str = "") -> bool:
    """A player blurb opens with his name ("Porter was traded...", "Trey Murphy III: ..."). Columns and
    notebooks that mention many players ("Fantasy hoops notebook: Karabell on Gilgeous-Alexander, Sabonis")
    don't, and must not give everyone they mention a role change (seen in live data)."""
    from agents.web_news import norm_name
    words = norm_name(name).split()
    if not words:
        return False
    last = words[-1]
    for text in (headline, story):
        head = norm_name(" ".join((text or "").split()[:4])).split()
        if last in head or (len(words) > 1 and words[0] in head[:1]):
            return True
    return False


def role_kind(text: str) -> str | None:
    for kind, rx in ROLE_KIND:
        if re.search(rx, text or "", re.IGNORECASE):
            return kind
    return None


def role_expiry(kind: str, text: str, published: date) -> date:
    """Explicit "until/through <day>" or a return date (parse_return_date: "could return Friday") when the
    text names one, else ROLE_DAYS[kind] after the news."""
    from agents.ir_options import MONTH_DAY, MONTHS, WEEKDAY, WEEKDAYS, parse_return_date
    for sent in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text or ""):
        if not UNTIL.search(sent):
            continue
        tail = sent[UNTIL.search(sent).end():]
        m = MONTH_DAY.search(tail)
        if m:
            mo = MONTHS[m.group(1)[:3].lower()]
            y = published.year + (1 if mo < published.month - 6 else 0)
            try:
                return date(y, mo, int(m.group(2)))
            except ValueError:
                pass
        w = WEEKDAY.search(tail)
        if w:
            return published + timedelta(days=(WEEKDAYS.index(w.group(1).lower()) - published.weekday()) % 7)
    d = parse_return_date(text or "", published)
    if d and kind in ("start", "minutes", "bench") and d > published:
        return d
    return published + timedelta(days=ROLE_DAYS[kind])


@dataclass
class RoleMultiplier:
    kind: str                  # start | bench | minutes | trade
    mult: float
    expires: date
    since: date                # news date
    games_since: int
    evidence: str
    headline: str
    applied: bool = True       # False: news found, but the log doesn't back a multiplier (shown, not used)

    def text(self) -> str:
        if not self.applied:
            return f"role news ({self.kind}, {self.since:%b %d}) not applied: {self.evidence}"
        return f"role x{self.mult:.2f} ({self.kind}, news {self.since:%b %d}) until {self.expires:%b %d}: {self.evidence}"


def _mean(xs):
    return statistics.fmean(xs) if xs else None


def role_multiplier(kind: str, published: date, headline: str, text: str, log: list[Game],
                    day_of, base: float | None) -> RoleMultiplier:
    """`log`: games played (oldest first); `day_of(period) -> date`; `base`: his form FP/G (fallback)."""
    expires = role_expiry(kind, text, published)
    before = [g for g in log if day_of(g.period) < published][-15:]
    after = [g for g in log if day_of(g.period) >= published]
    ref = _mean([g.fp for g in before]) or base
    ref_min = _mean([g.minutes for g in before])
    if not ref or ref <= 0:
        return RoleMultiplier(kind, 1.0, expires, published, len(after), "no game log to measure it", headline, False)
    n = len(after)
    if n:
        obs, mins = _mean([g.fp for g in after]), _mean([g.minutes for g in after])
        mult = 1 + (obs / ref - 1) * n / (n + 2)
        ev = (f"{n} game(s) since: {obs:.1f} FP, {mins:.0f} min vs {ref:.1f} FP, "
              f"{ref_min or 0:.0f} min before")
    elif kind == "trade":
        return RoleMultiplier(kind, 1.0, expires, published, 0, "no game with the new team yet", headline, False)
    else:
        if len(log) < PROXY_MIN_GAMES:
            return RoleMultiplier(kind, 1.0, expires, published, 0,
                                  f"no game since and only {len(log)} games to estimate from", headline, False)
        mins = sorted(g.minutes for g in log)
        k = max(2, len(log) // 3)
        if kind == "start":
            cut = mins[-k]
            pick = [g for g in log if g.minutes >= cut]
            label = f"his {len(pick)} highest-minute games ({cut:.0f}+ min)"
        else:
            cut = mins[k - 1]
            pick = [g for g in log if g.minutes <= cut]
            label = f"his {len(pick)} lowest-minute games (<= {cut:.0f} min)"
        proxy = _mean([g.fp for g in pick])
        mult = 1 + (proxy / ref - 1) * 0.5
        ev = f"no game since; proxy {label}: {proxy:.1f} FP vs {ref:.1f}, half weight"
    mult = round(min(ROLE_CLAMP[1], max(ROLE_CLAMP[0], mult)), 3)
    applied = abs(mult - 1) >= ROLE_MIN_EFFECT
    if not applied:
        ev += " (effect under 3%, not applied)"
    return RoleMultiplier(kind, mult, expires, published, n, ev, headline, applied)


# ---------------- 3. rest pattern ----------------

def is_rest(text: str) -> bool:
    return bool(REST.search(text or ""))


@dataclass
class RestPattern:
    b2b: int                   # second nights where he played the first night
    sat: int                   # ... and sat the second
    rest_items: int            # "(rest)" news items, last 14 days
    p_sit: float               # applied to future second nights (0 = no pattern)
    sat_periods: list[int] = field(default_factory=list)

    @property
    def active(self) -> bool:
        return self.p_sit > 0

    def text(self) -> str:
        base = (f"sat {self.sat} of {self.b2b} back-to-back second nights after playing the first, "
                f"{self.rest_items} rest item(s) in news")
        return (f"rest pattern: {base} -> 2nd nights x{1 - self.p_sit:.2f}" if self.active
                else f"no rest pattern ({base})")


def back_to_back_seconds(team_periods: set[int]) -> set[int]:
    return {p for p in team_periods if p - 1 in team_periods}


def rest_pattern(log: list[Game], game_days: set[int], through: int, rest_items: int) -> RestPattern:
    """Back-to-back second nights through `through` (final stats only) where he played the first night.
    `game_days`: his team's game days (his stat splits, DNPs included). A sit = one-game absence: he also
    played his team's next game (a second night with no later game yet is left out)."""
    played = {g.period for g in log}
    days = sorted(p for p in game_days if p <= through)
    nxt = {p: q for p, q in zip(days, days[1:])}
    seconds = sorted(p for p in back_to_back_seconds(set(days)) if p - 1 in played and (p in played or p in nxt))
    sat = [p for p in seconds if p not in played and nxt[p] in played]
    n = len(seconds)
    evidence = len(sat) >= 2 or (len(sat) >= 1 and rest_items >= 1)
    p_sit = round(len(sat) / (n + 1), 3) if evidence and n else 0.0   # +1: shrink small samples
    return RestPattern(n, len(sat), rest_items, p_sit, sat)


# ---------------- combined ----------------

@dataclass
class Adjustment:
    name: str
    avail: Availability | None = None
    role: RoleMultiplier | None = None
    rest: RestPattern | None = None
    period_weights: dict[int, float] = field(default_factory=dict)   # role + rest, by period

    def lines(self) -> list[str]:
        out = [self.avail.text()] if self.avail else []
        if self.role:
            out.append(self.role.text())
        if self.rest and (self.rest.active or self.rest.rest_items):
            out.append(self.rest.text())
        return out

    def why(self) -> str:
        """Short text for a proposal's "why"."""
        parts = [f"avail {self.avail.shown:.0%}"] if self.avail else []
        if self.role and self.role.applied:
            parts.append(f"role x{self.role.mult:.2f} ({self.role.kind}) to {self.role.expires:%b %d}")
        if self.rest and self.rest.active:
            parts.append(f"sits B2B 2nd nights ({self.rest.sat}/{self.rest.b2b}) x{1 - self.rest.p_sit:.2f}")
        return ", ".join(parts)


def period_weights(role: RoleMultiplier | None, rest: RestPattern | None, future: dict[int, date],
                   team_periods: set[int], today: date) -> dict[int, float]:
    """Per-period multipliers for his scheduled games (`future`: period -> game date; `team_periods`: his
    current team's game days, for future back-to-backs)."""
    out = {}
    seconds = back_to_back_seconds(team_periods) if rest and rest.active else set()
    for p, d in future.items():
        w = 1.0
        if role and role.applied and today <= d <= role.expires:
            w *= role.mult
        if p in seconds:
            w *= 1 - rest.p_sit
        if w != 1.0:
            out[p] = round(w, 4)
    return out
