"""IR options: when an IR player is (or may soon be) back, list the choices, never one fixed move. Read-only.

Triggers, per IR player:
- healthy on IR (no longer OUT): the IR roster lock is blocking ALL adds right now, or
- OUT, but news names a return day within RETURN_HORIZON_DAYS of the decision window.

Options, each its own `kind="ir"` proposal (own id to approve or reject):
- activate him + drop one of the lowest few active players (week / ROS impact each),
- activate him + move an active OUT player into the IR slot he frees (no drop),
- keep him on IR (only while he is still OUT; a healthy player on IR blocks every add).

Valuation reuses the scout's math (best_week over the matchup's remaining days) and its replacement
level for ROS: dropping someone costs his ROS FP minus the best compatible free agent's.
A "possible" return is uncertain, so his games are weighted like a day-to-day player's
(STATUS_WEIGHT["DAY_TO_DAY"]) for this week; ROS uses his full per-game value.
Activation and drops are not acquisitions (they don't touch the 7-per-matchup limit).
"""
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from agents.waiver_scout import Asset, Replacement, asset_from_player, best_week, over_replacement, ros_value
from core.league_settings import tz_label
from core.projection import STATUS_WEIGHT, UNAVAILABLE, per_game_fp

RETURN_HORIZON_DAYS = 3      # news return within this many days of the target day -> list options
RETURN_WEIGHT = STATUS_WEIGHT["DAY_TO_DAY"]  # a possible return is as uncertain as a day-to-day tag
DROP_CANDIDATES = 3          # lowest active players offered as the drop
ROS_WEIGHT = 0.5             # same as the scout's Move.score

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
RETURN_CUE = re.compile(
    r"(as soon as|as early as|next (chance|opportunity)|could return|expected to return|targeting|"
    r"aiming|slated to return|on track to return|set to return|return (on|against)|"
    r"will return|could (play|suit up|be back)|make (his|a) return)", re.IGNORECASE)
MONTH_DAY = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\b",
                       re.IGNORECASE)
WEEKDAY = re.compile(r"\b(" + "|".join(WEEKDAYS) + r")\b", re.IGNORECASE)
# One-game absences, only with a rest-type reason (rest, injury management, a back-to-back): "ruled out for Monday's game", "Resting Monday".
# The earliest return is the day after that game; multi-week wording never counts as a one-game absence.
ONE_GAME_OUT = re.compile(
    r"\b(ruled out|(is|be|been|remains?) out|will (sit|miss)|sit(s|ting)? out|held out|rest(s|ing)?|"
    r"won'?t play|will not play|not play)\b[^.]{0,40}?\b(" + "|".join(WEEKDAYS) + r")\b", re.IGNORECASE)
REST_CUE = re.compile(r"\b(rest(s|ing|ed)?|injury management|load management|maintenance|back-to-back|"
                      r"personal reasons|day off)\b", re.IGNORECASE)
LONG_ABSENCE = re.compile(r"\b(weeks?|months?|indefinitely|surgery|season|extended|several games|multiple games|"
                          r"week-to-week)\b", re.IGNORECASE)


def parse_return_date(text: str, published: date) -> date | None:
    """Earliest return day named in a sentence that talks about a return, else None.

    "could return ... as soon as Dec. 10" -> Dec 10. "His next chance to suit up will come Thursday"
    -> the first Thursday on or after the publish date. Sentences without a return cue are ignored
    ("won't play in Sunday's game" is not a return date).
    """
    found = []
    for sent in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text):
        if not RETURN_CUE.search(sent):
            continue
        for mon, day in MONTH_DAY.findall(sent):
            m = MONTHS[mon[:3].lower()]
            y = published.year + (1 if m < published.month - 6 else 0)  # "Jan 3" written in December
            try:
                found.append(date(y, m, int(day)))
            except ValueError:
                pass
        for wd in WEEKDAY.findall(sent):
            ahead = (WEEKDAYS.index(wd.lower()) - published.weekday()) % 7
            found.append(published + timedelta(days=ahead))
    if REST_CUE.search(text) and not LONG_ABSENCE.search(text):
        for m in ONE_GAME_OUT.finditer(text.replace("\u2019", "'")):
            ahead = (WEEKDAYS.index(m.group(m.lastindex).lower()) - published.weekday()) % 7
            found.append(published + timedelta(days=ahead + 1))   # back the day after that game, at the earliest
    future = [d for d in found if d >= published]
    return min(future) if future else None


def next_return(items, now: datetime, espn: date | None = None, days: int = 14) -> tuple[date | None, str]:
    """(return day still ahead, the line behind it). ESPN's expectedReturnDate wins while it is ahead; else
    the NEWEST news item naming a day that hasn't passed. A day that already passed is stale (he may have
    played since, then sat again: Barrett's Dec 7 "next chance Thursday" was still picked on Dec 14), so it
    is skipped and only mentioned when nothing newer names a day. `items`: NewsItems, newest first."""
    today = now.date()
    stale = None
    for i in items:
        d = parse_return_date(i.headline + ". " + i.story, i.published.date())
        if not d:
            continue
        text = i.story if len(i.story) > len(i.headline) else i.headline
        if i.headline and i.headline not in text:
            text = f"{i.headline.rstrip(' .')}. {text}"
        if d >= today:
            if espn and espn >= today:
                return espn, f"ESPN expects him back {espn:%a %b %d}; news {i.published:%b %d}: {text[:200]}"
            return d, f"{i.published:%b %d}: {text[:220]}"
        stale = stale or (d, i)
    if espn and espn >= today:
        return espn, f"ESPN expects him back {espn:%a %b %d} (no news names a day)"
    if stale:
        d, i = stale
        return None, (f"news return day {d:%a %b %d} has passed ({i.published:%b %d} item) and nothing newer names "
                      f"one: date unknown")
    return None, f"no return date in news ({days} days)"


def return_news(player, now: datetime, days: int = 14) -> tuple[date | None, str]:
    """(return day still ahead, its line) for a Player fetched with include_news=True (see next_return)."""
    from agents.news_monitor import recent_news
    return next_return(recent_news(player, days=days, now=now), now,
                       getattr(player, "expected_return_date", None), days)


# ---------------- pure valuation (unit-tested) ----------------

@dataclass
class IROption:
    action: str                 # "activate_drop" | "activate_swap" | "keep"
    returning: Asset
    other: Asset | None = None  # the drop (activate_drop) or the OUT player sent to IR (activate_swap)
    week_gain: float = 0.0      # change in our best lineup over the rest of this matchup
    ros_delta: float = 0.0      # ROS FP change after this matchup, over replacement level
    repl_name: str | None = None  # the free agent that sets the drop's replacement level

    @property
    def score(self) -> float:
        return self.week_gain + ROS_WEIGHT * self.ros_delta


def options_for(returning: Asset, full_fp: float, active: list[Asset], drops: list[Asset],
                out_active: list[Asset], periods: list[int], now_by_period: dict[int, datetime],
                ros_from: int, healthy: bool, repl: Replacement | None = None) -> list[IROption]:
    """All options for one IR player, best first; `keep` last (and only while he is still OUT).

    week_gain: vs the status quo this matchup (he stays on IR and scores nothing). `returning.fp` is
    this week's uncertainty-weighted value.
    ros_delta: he comes back after this matchup whichever option we pick, and an activation always
    needs a roster spot, so the only rest-of-season difference between options is who we lose for
    good: minus the drop's ROS FP over replacement (his raw ROS minus the best compatible free agent's,
    floored at 0; raw ROS if `repl` is None). 0 for a swap, where the OUT player keeps his spot on IR.
    `full_fp` (his healthy per-game value) is kept for callers' text.
    """
    base = best_week(active, periods, now_by_period)
    opts = []
    for d in drops:
        trial = [a for a in active if a is not d] + [returning]
        lvl, name = repl.level(d) if repl else (0.0, None)
        opts.append(IROption("activate_drop", returning, d, best_week(trial, periods, now_by_period) - base,
                             -over_replacement(d, ros_value(d, ros_from), lvl), name))
    for o in out_active:
        trial = [a for a in active if a is not o] + [returning]
        opts.append(IROption("activate_swap", returning, o, best_week(trial, periods, now_by_period) - base, 0.0))
    opts.sort(key=lambda x: -x.score)
    if not healthy:
        opts.append(IROption("keep", returning))
    return opts


# ---------------- ESPN adapter + proposals ----------------

@dataclass
class IREntry:
    name: str
    status: str
    healthy: bool
    return_day: date | None
    return_period: int | None
    first_tip: datetime | None
    news: str
    options: list[IROption] = field(default_factory=list)


@dataclass
class IRReport:
    entries: list[IREntry] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    proposals: list = field(default_factory=list)
    ir_full: bool = False
    drop_names: list[str] = field(default_factory=list)


def _first_game_on_or_after(a: Asset, day: date, now: datetime | None = None) -> tuple[int | None, datetime | None]:
    """His first game on or after `day` that hasn't tipped yet (a tipped game can't be activated for)."""
    for p in sorted(a.games):
        if a.games[p].date() >= day and (now is None or a.games[p] > now):
            return p, a.games[p]
    return None, None


def run_ir(league, team, year: int, win, now: datetime, scout=None, ir_slots: int = 3) -> IRReport:
    from agents import adjustments
    from agents.news_monitor import check_lines
    from agents.waiver_scout import matchup_periods, roster_assets, stamp
    from core.models import PlayerView
    from core.proposal import Proposal
    from core.timing import roster_deadline

    rep = IRReport()
    ir = [p for p in team.roster if p.lineupSlot == "IR"]
    rep.ir_full = len(ir) >= ir_slots
    if not ir:
        return rep
    target_day = win.closes_at.date() if win.closes_at else now.date()
    periods, now_by_period, ros_from = matchup_periods(league, win, now)
    active = roster_assets(team, year)
    drops = (scout.lowest_active if scout and scout.lowest_active
             else sorted(active, key=lambda a: a.fp)[:DROP_CANDIDATES])[:DROP_CANDIDATES]
    by_name = {a.name: a for a in active}
    drops = [by_name[d.name] for d in drops if d.name in by_name]  # same objects as `active`
    rep.drop_names = [d.name for d in drops]
    roster_by_name = {p.name: p for p in team.roster}
    repl = scout.replacement if scout is not None and scout.replacement is not None else None
    if repl is None:  # scout skipped the pool (no acquisitions left): ROS is after this matchup anyway
        from agents.waiver_scout import fetch_pool
        repl = Replacement.from_pool([asset_from_player(pl, year, st) for pl, st, _ in fetch_pool(league)],
                                     ros_from)
    out_active = [a for a in active if roster_by_name[a.name].injuryStatus in UNAVAILABLE]

    ids = {p.playerId for p in ir} | {roster_by_name[d.name].playerId for d in drops} | \
          {roster_by_name[o.name].playerId for o in out_active}
    got = league.player_info(playerId=list(ids), include_news=True)
    info = {p.playerId: p for p in (got if isinstance(got, list) else [got])}

    for p in ir:
        v = PlayerView.from_espn(p, year)
        healthy = v.injury not in UNAVAILABLE
        ret_day, line = return_news(info[p.playerId], now) if p.playerId in info else (None, "no news fetched")
        start_day = now.date() if healthy else ret_day
        if start_day and win.rosters_locked:            # activated now, he counts from the next game day
            start_day = max(start_day, target_day)
        ret_asset = asset_from_player(p, year)
        rp, tip = _first_game_on_or_after(ret_asset, start_day, now) if start_day else (None, None)
        entry = IREntry(p.name, v.injury, healthy, ret_day, rp, tip, line)
        rep.entries.append(entry)
        soon = healthy or (ret_day is not None and ret_day <= target_day + timedelta(days=RETURN_HORIZON_DAYS))
        if healthy:
            rep.warnings.append(f"!! IR roster lock: {p.name} is {v.injury} on IR. ESPN blocks ALL adds until he is "
                                f"activated (or dropped). Pick an option below.")
        if not soon or rp is None:
            continue

        full = per_game_fp(v)
        ret_asset.fp = full * (1.0 if healthy else RETURN_WEIGHT)
        ret_asset.available_from = rp
        ret_asset.current_slot = "BE"  # where an activated player lands
        entry.options = options_for(ret_asset, full, active, drops, out_active,
                                    periods, now_by_period, ros_from, healthy, repl)

        ret_checks = [f"[Return] {line}"]
        if p.playerId in info:  # game log only: the return line above is the news that matters
            ret_checks += [f"[Return] {c}" for c in check_lines(info[p.playerId], year, win.stats_final_through, now)
                           if not c.startswith("news")]
        week_note = ("" if healthy else
                     f" This week counts his games at {RETURN_WEIGHT:.0%} (return not confirmed).")
        ret_games = [ret_asset.games[q] for q in periods if q in ret_asset.games and q >= rp]
        games_txt = " ".join(f"{t:%a}" for t in ret_games) or "none this matchup"
        for o in entry.options:
            closes = roster_deadline(league, rp, tip)   # useless once his first game back has tipped, or rosters locked
            if o.action == "keep":
                best = max((x for x in entry.options if x.action != "keep"), key=lambda x: x.score, default=None)
                move = stamp({"action": "keep", "player": p.name, "player_id": p.playerId}, win, closes)
                rep.proposals.append(Proposal(
                    kind="ir", move=move,
                    title=f"KEEP {p.name} on IR (return {_day(ret_day)})",
                    why=f"Wait for confirmation that he plays. Allowed only while ESPN lists him OUT; once he is "
                        f"upgraded, he is illegal on IR and the lock blocks every add until he is activated.",
                    week_fp=0.0, ros_fp=0.0,
                    give_up=(f"His games if he does play ({games_txt}): best activation was "
                             f"{best.week_gain:+.1f} FP this week." if best else f"His games ({games_txt})."),
                    closes_at=closes,
                    how="No ESPN change now. Re-check his status before each run; activating later still "
                        "needs a drop.",
                    checks=ret_checks))
                continue
            o_id = roster_by_name[o.other.name].playerId
            ov = o.other.view
            o_checks = [f"[{'Drop' if o.action == 'activate_drop' else 'To IR'}] {c}"
                        for c in check_lines(info[o_id], year, win.stats_final_through, now)] if o_id in info else []
            if o.action == "activate_drop":
                move = stamp({"action": "activate_drop", "activate": p.name, "activate_id": p.playerId,
                              "drop": o.other.name, "drop_id": o_id}, win, closes)
                title = f"ACTIVATE {p.name} from IR, DROP {o.other.name}"
                give = (f"{o.other.name} for good ({o.ros_delta:+.0f} ROS FP over replacement, "
                        f"{o.repl_name or 'no compatible FA'}): "
                        f"{ov.fpg_season or 0:.1f} FP/G season, "
                        f"{'-' if ov.fpg_l15 is None else f'{ov.fpg_l15:.1f}'} L15. No acquisition used.")
                how = (f"Drop {o.other.name} first (frees the active spot), then move {p.name} IR -> bench. "
                       f"Before {closes:%a %b %d %H:%M} {tz_label()}.")
            else:
                move = stamp({"action": "activate_swap", "activate": p.name, "activate_id": p.playerId,
                              "to_ir": o.other.name, "to_ir_id": o_id}, win, closes)
                title = f"ACTIVATE {p.name} from IR, MOVE {o.other.name} (OUT) to IR"
                give = f"Nothing permanent: {o.other.name} keeps his roster spot on IR."
                how = f"Move {o.other.name} -> IR, then {p.name} IR -> bench. Before {closes:%a %b %d %H:%M} {tz_label()}."
            rep.proposals.append(Proposal(
                kind="ir", move=move, title=title,
                why=(f"{p.name} {'is healthy' if healthy else 'may return ' + _day(ret_day)}: "
                     f"{full:.1f} FP/G healthy, games {games_txt}.{week_note}"
                     + (f" ROS adjusted for {adj_txt}." if (adj_txt := adjustments.why(p.name, o.other.name)) else "")),
                week_fp=round(o.week_gain, 1), ros_fp=round(o.ros_delta),
                give_up=give, closes_at=closes, how=how,
                checks=ret_checks + o_checks))

    if rep.ir_full and any(e.options for e in rep.entries):
        rep.warnings.append(f"IR is full ({len(ir)}/{ir_slots}): no open IR slot for a new injury until someone "
                            f"is activated or dropped.")
    multi = [e.name for e in rep.entries if e.options]
    if len(multi) > 1:
        rep.warnings.append(f"Options for {', '.join(multi)} share the same drop candidates: approve at most one "
                            f"drop per player (each activation needs its own drop).")
    return rep


def _day(d: date | None) -> str:
    return f"{d:%a %b %d}" if d else "date unknown"
