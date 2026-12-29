"""Action tracking: did the user make the moves we proposed? Read-only toward ESPN.

The user makes every move in the ESPN app. Each alert poll and daily run compares OUR team's ESPN activity
(found by team id, never by name) and roster slots with the open proposals, and appends to
reports/decisions.jsonl (gitignored, personal data):

- "taken": the move shows up in the feed (or, for lineups, in that day's roster slots), with `at` = when it
  happened (ESPN's timestamp). Matching per kind:
    add_drop  our add of `add_id` and our drop of `drop_id`;
    ir        activate_drop: `activate_id` leaves the IR slot + our drop of `drop_id`;
              activate_swap: `activate_id` leaves IR + `to_ir_id` goes to IR;
              keep: at its deadline, he never left IR (taken at `closes_at`);
    trade     one ESPN trade item where we send exactly `give_ids` and receive exactly `get_ids`;
    lineup    every change holds in that period's slots (a starter in any starting slot counts: who starts
              is what scores), timestamped by our latest lineup move for those players.
  Feed items count from SLACK before the proposal was first seen until GRACE after its `closes_at`
  (waiver claims process later: WAIVER_GRACE). Where rosters lock at the day's first tip, that is the deadline of every
  add, drop, IR move and trade; one made just after it is taken, with a note that it counts from the next game day.
- "not taken": past `closes_at` + grace with no match. If the same move shows up later, the note says when.
- "cancelled": after a match (or one of our own moves that wasn't proposed), open proposals that conflict with it:
  the same drop or add, a player who just left the roster, the same returning IR player, the same lineup
  day. The rest are recomputed by a new run (new ids); proposals that run no longer makes are "superseded".

Several proposals can describe the same move (the daily run re-proposes it with a new date-scoped id): the
newest one is "taken", the older ones are cancelled as the same move.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from core.config import ROOT
from core.league_settings import NON_STARTER, current
from core.proposal import Proposal

CACHE = ROOT / "cache"
STATE_FILE = "tracked_proposals.json"
LOOKBACK_DAYS = 7               # proposal files read (same window as decide.py)
FEED_TOPICS = 200               # ~2 weeks of league activity incl. lineup moves (checked live: 0.3 s)
GRACE = timedelta(minutes=15)   # feed lag after a deadline
WAIVER_GRACE = timedelta(hours=30)   # a claim placed before the deadline processes with the waiver run
SLACK = timedelta(minutes=15)   # a run reads rosters before it writes its proposals
OPEN_FOR = timedelta(days=1)    # proposals without a deadline
PAIR = timedelta(hours=3)       # the two halves of one move (add + drop, activation + drop) happen together
DECISIONS = ("taken", "not taken", "cancelled", "superseded")

# ESPN message types (kona_league_communication). Team field per type, checked live Dec 13.
FA_ADD, WAIVER_ADD, DROP_A, DROP_B, DROP_C, TRADED, MOVED = 178, 180, 179, 181, 239, 244, 188
FEED_TYPES = (FA_ADD, WAIVER_ADD, DROP_A, DROP_B, DROP_C, TRADED, MOVED)
IR = "IR"


# ---------------- our activity feed ----------------

@dataclass(frozen=True)
class Event:
    when: datetime
    kind: str                     # add | drop | trade_out | trade_in | slot
    player_id: int
    topic_id: str = ""            # one ESPN action (a trade's or a lineup save's messages share it)
    msg_id: str = ""
    other_team: int | None = None  # trades: the other team's id
    from_slot: str = ""           # slot moves (ESPN slot names: PG ... UT, BE, IR)
    to_slot: str = ""
    period: int = 0               # slot moves: the scoring period the move is for (0 = not given)

    @property
    def key(self) -> str:
        return self.msg_id or f"{self.topic_id}|{self.kind}|{self.player_id}|{self.when.isoformat()}"


def _slot(sid) -> str:
    from espn_api.basketball.constant import POSITION_MAP
    return POSITION_MAP.get(sid, str(sid)) if isinstance(sid, int) else ""


def parse_events(topics: list[dict], team_id: int) -> list[Event]:
    """Raw ESPN communication topics -> our team's events, oldest first. Team ids only, no names."""
    out = []
    for t in topics:
        t_when = datetime.fromtimestamp(t["date"] / 1000)
        tid = str(t.get("id") or "")
        for m in t.get("messages", []):
            typ, pid = m.get("messageTypeId"), m.get("targetId")
            if pid is None:
                continue
            when = datetime.fromtimestamp(m["date"] / 1000) if m.get("date") else t_when
            base = dict(when=when, player_id=pid, topic_id=tid, msg_id=str(m.get("id") or ""))
            if typ in (FA_ADD, WAIVER_ADD) and m.get("to") == team_id:
                out.append(Event(kind="add", **base))
            elif typ in (DROP_A, DROP_B) and m.get("to") == team_id:
                out.append(Event(kind="drop", **base))
            elif typ == DROP_C and m.get("for") == team_id:
                out.append(Event(kind="drop", **base))
            elif typ == TRADED and team_id in (m.get("from"), m.get("to")) and m.get("from") != m.get("to"):
                out_ = m.get("from") == team_id
                out.append(Event(kind="trade_out" if out_ else "trade_in",
                                 other_team=m.get("to") if out_ else m.get("from"), **base))
            elif typ == MOVED and m.get("for") == team_id:
                per = t.get("targetId")
                out.append(Event(kind="slot", from_slot=_slot(m.get("from")), to_slot=_slot(m.get("to")),
                                 period=per if isinstance(per, int) else 0, **base))
    return sorted(out, key=lambda e: e.when)


def fetch_feed(league, size: int = FEED_TOPICS) -> list[dict]:
    filters = {"topics": {"filterType": {"value": ["ACTIVITY_TRANSACTIONS"]}, "limit": size,
                          "limitPerMessageSet": {"value": 25}, "offset": 0,
                          "sortMessageDate": {"sortPriority": 1, "sortAsc": False},
                          "sortFor": {"sortPriority": 2, "sortAsc": False},
                          "filterIncludeMessageTypeIds": {"value": list(FEED_TYPES)}}}
    d = league.espn_request.league_get(extend="/communication/", params={"view": "kona_league_communication"},
                                       headers={"x-fantasy-filter": json.dumps(filters)})
    return d.get("topics", [])


def period_slots(league, team_id: int, period: int) -> dict[str, tuple[int, str]]:
    """Our roster for one scoring period: player name -> (player id, ESPN slot name). One request."""
    r = league.espn_request.league_get(params={"view": "mRoster", "scoringPeriodId": period, "forTeamId": team_id})
    team = next((t for t in r.get("teams", []) if t.get("id") == team_id), None)
    out = {}
    for e in (team or {}).get("roster", {}).get("entries", []):
        name = e.get("playerPoolEntry", {}).get("player", {}).get("fullName")
        if name:
            out[name] = (e.get("playerId"), _slot(e.get("lineupSlotId")))
    return out


# ---------------- open proposals ----------------

@dataclass
class Tracked:
    p: Proposal
    first_seen: datetime          # earliest `generated` of a proposal file holding it
    source: str = ""

    @property
    def id(self) -> str:
        return self.p.id

    @property
    def start(self) -> datetime:
        return self.first_seen - SLACK

    @property
    def deadline(self) -> datetime:
        return self.p.closes_at or (self.first_seen + OPEN_FOR)

    @property
    def end(self) -> datetime:
        late = WAIVER_GRACE if self.p.kind == "add_drop" and self.p.move.get("via") == "waivers" else GRACE
        return self.deadline + late


def read_proposal_files(reports_dir: Path, lookback_days: int = LOOKBACK_DAYS) -> dict[str, Tracked]:
    files = sorted(reports_dir.glob("*.proposals.json"))
    days = sorted({f.name[:10] for f in files}, reverse=True)[:lookback_days]
    out: dict[str, Tracked] = {}
    for f in files:
        if f.name[:10] not in days:
            continue
        d = json.loads(f.read_text(encoding="utf-8"))
        gen = datetime.fromisoformat(d["generated"])
        for pd in d.get("proposals", []):
            p = Proposal.from_dict(pd)
            if p.id != pd.get("id"):
                continue   # edited by hand: contents no longer match the id
            if p.id not in out or gen < out[p.id].first_seen:
                out[p.id] = Tracked(p, gen, f.name)
    return out


def load_state(cache_dir: Path) -> dict[str, Tracked]:
    f = cache_dir / STATE_FILE
    if not f.exists():
        return {}
    raw = json.loads(f.read_text(encoding="utf-8")).get("open", {})
    return {pid: Tracked(Proposal.from_dict(v["proposal"]), datetime.fromisoformat(v["first_seen"]),
                         v.get("source", "")) for pid, v in raw.items()}


def save_state(open_: dict[str, Tracked], now: datetime, cache_dir: Path) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    data = {pid: {"proposal": t.p.to_dict(), "first_seen": t.first_seen.isoformat(), "source": t.source}
            for pid, t in open_.items()}
    (cache_dir / STATE_FILE).write_text(json.dumps({"saved": now.isoformat(timespec="seconds"), "open": data},
                                                   indent=1, default=str), encoding="utf-8")


def closed_ids(decisions: list[dict]) -> set[str]:
    return {d["id"] for d in decisions if d.get("decision") in DECISIONS}


def open_proposals(reports_dir: Path, cache_dir: Path, decisions: list[dict]) -> dict[str, Tracked]:
    """Proposals from the last week's files plus remembered ones (a re-run can rewrite a file), minus closed."""
    found = load_state(cache_dir)
    for pid, t in read_proposal_files(reports_dir).items():
        if pid not in found or t.first_seen < found[pid].first_seen:
            found[pid] = t
    done = closed_ids(decisions)
    return {pid: t for pid, t in found.items() if pid not in done}


# ---------------- matching ----------------

@dataclass
class Match:
    when: datetime | None
    keys: frozenset = frozenset()
    note: str = ""


def _all(evs, kind, pid, pred=lambda e: True):
    return [e for e in evs if e.kind == kind and e.player_id == pid and pred(e)]


def _both(xs: list[Event], ys: list[Event]) -> Match | None:
    """The two halves of one move (add + drop, activation + drop or swap): the closest pair within PAIR."""
    pairs = [(abs((a.when - b.when).total_seconds()), a, b) for a in xs for b in ys]
    pairs = [p for p in pairs if p[0] <= PAIR.total_seconds()]
    if not pairs:
        return None
    _, a, b = min(pairs, key=lambda p: (p[0], p[1].when))
    return Match(max(a.when, b.when), frozenset({a.key, b.key}))


def _one(xs: list[Event]) -> Match | None:
    """A one-event move (an add into an open roster spot, an activation with no drop): the earliest."""
    if not xs:
        return None
    e = min(xs, key=lambda e: e.when)
    return Match(e.when, frozenset({e.key}))


def match_roster_move(t: Tracked, evs: list[Event]) -> Match | None:
    """add_drop / ir activate_* / trade against feed events already limited to the proposal's window."""
    m, kind = t.p.move, t.p.kind
    if kind == "add_drop":
        adds = _all(evs, "add", m.get("add_id"))
        if m.get("drop_id") is None:                  # open roster spot (engine/moves.py): the add alone
            return _one(adds)
        return _both(adds, _all(evs, "drop", m.get("drop_id")))
    if kind == "ir":
        if m.get("action") == "ir_add":               # engine/moves.py: OUT player to IR, then the add
            return _both(_all(evs, "slot", m.get("to_ir_id"), lambda e: e.to_slot == IR),
                         _all(evs, "add", m.get("add_id")))
        out_of_ir = _all(evs, "slot", m.get("activate_id"), lambda e: e.from_slot == IR and e.to_slot != IR)
        if m.get("action") == "activate":             # open roster spot: the activation alone
            return _one(out_of_ir)
        if m.get("action") == "activate_drop":
            return _both(out_of_ir, _all(evs, "drop", m.get("drop_id")))
        if m.get("action") == "activate_swap":
            return _both(out_of_ir, _all(evs, "slot", m.get("to_ir_id"), lambda e: e.to_slot == IR))
        return None
    if kind == "trade":
        give, get = set(m.get("give_ids") or []), set(m.get("get_ids") or [])
        by_topic: dict[str, list[Event]] = {}
        for e in evs:
            if e.kind in ("trade_out", "trade_in"):
                by_topic.setdefault(e.topic_id, []).append(e)
        for es in by_topic.values():
            sent = {e.player_id for e in es if e.kind == "trade_out"}
            got = {e.player_id for e in es if e.kind == "trade_in"}
            if sent == give and got == get:
                return Match(max(e.when for e in es), frozenset(e.key for e in es))
    return None


def lineup_status(t: Tracked, slots: dict[str, tuple[int, str]] | None) -> tuple[int, int, list[str]]:
    """(changes in place, changes, misses) for a lineup proposal against that period's roster slots."""
    changes = t.p.move.get("changes") or []
    if slots is None:
        return 0, len(changes), ["roster slots unavailable"]
    ok, misses = 0, []
    for player, _frm, to in changes:
        if player not in slots:
            misses.append(f"{player} not on the roster")
            continue
        now_slot = slots[player][1]
        starts = to not in NON_STARTER
        if now_slot == to or (starts and now_slot not in NON_STARTER):
            ok += 1
        else:
            misses.append(f"{player} {now_slot} (proposed {to})")
    return ok, len(changes), misses


def match_lineup(t: Tracked, slots, evs: list[Event]) -> Match | None:
    ok, n, _ = lineup_status(t, slots)
    if n == 0 or ok < n:
        return None
    ids = {slots[pl][0] for pl, _f, _t in t.p.move["changes"] if pl in slots}
    per = t.p.move.get("period")
    moves = [e for e in evs if e.kind == "slot" and e.player_id in ids and e.period in (0, per)]
    if moves:
        return Match(max(e.when for e in moves), frozenset(e.key for e in moves))
    return Match(None, frozenset(), "no lineup move in the feed for these players: time of the check")


def late_note(p: Proposal, when: datetime) -> str:
    """For a roster move made after the first tip it had to beat."""
    if (p.kind == "lineup" or p.move.get("via") == "waivers" or p.closes_at is None or when <= p.closes_at
            or not current().rosters_lock_at_first_tip):
        return ""
    return "made after that day's first tip: it counts from the next game day"


# ---------------- conflicts ----------------

@dataclass
class Footprint:
    leaves: set = field(default_factory=set)        # player ids leaving our roster
    joins: set = field(default_factory=set)         # player ids joining it
    ir: set = field(default_factory=set)            # player ids whose IR slot changes (or stays: keep)
    leave_names: set = field(default_factory=set)
    lineup_period: int | None = None
    lineup_players: set = field(default_factory=set)
    lineup_slots: set = field(default_factory=set)  # starting slots a lineup proposal fills

    @property
    def involved(self) -> set:
        return self.leaves | self.joins | self.ir


def footprint(p: Proposal) -> Footprint:
    m, f = p.move, Footprint()
    if p.kind == "add_drop":
        f.leaves, f.joins, f.leave_names = {m.get("drop_id")}, {m.get("add_id")}, {m.get("drop")}
    elif p.kind == "ir":
        f.ir = {m.get(k) for k in ("activate_id", "to_ir_id", "player_id") if m.get(k) is not None}
        if m.get("add_id") is not None:
            f.joins = {m["add_id"]}
        if m.get("drop_id") is not None:
            f.leaves, f.leave_names = {m["drop_id"]}, {m.get("drop")}
    elif p.kind == "trade":
        f.leaves, f.joins = set(m.get("give_ids") or []), set(m.get("get_ids") or [])
        f.leave_names = set(m.get("give") or [])
    elif p.kind == "lineup":
        f.lineup_period = m.get("period")
        f.lineup_players = {c[0] for c in m.get("changes") or []}
        f.lineup_slots = {c[2] for c in m.get("changes") or [] if c[2] not in NON_STARTER}
    f.leaves.discard(None)
    f.joins.discard(None)
    f.leave_names.discard(None)
    return f


def event_footprint(evs: list[Event], names: dict[int, str]) -> Footprint:
    """One of our own moves (no proposal behind it), from its feed events."""
    f = Footprint()
    for e in evs:
        if e.kind in ("drop", "trade_out"):
            f.leaves.add(e.player_id)
            if e.player_id in names:
                f.leave_names.add(names[e.player_id])
        elif e.kind in ("add", "trade_in"):
            f.joins.add(e.player_id)
        elif e.kind == "slot" and IR in (e.from_slot, e.to_slot):
            f.ir.add(e.player_id)
    return f


def conflict(done: Footprint, p: Proposal) -> str | None:
    """Why an open proposal can no longer be made as proposed after `done` happened (None = no conflict)."""
    f = footprint(p)
    if done.leaves & f.leaves:
        return "same drop"
    if done.joins & f.joins:
        return "same add"
    if done.ir & f.ir:
        return "same IR player"
    if done.leaves & f.involved or done.leave_names & f.lineup_players:
        return "a player in it left the roster"
    if f.lineup_period is not None and done.lineup_period == f.lineup_period and (
            done.lineup_players & f.lineup_players or done.lineup_slots & f.lineup_slots):
        return "same lineup slot"
    return None


# ---------------- one tracking pass (pure) ----------------

@dataclass
class TrackReport:
    now: datetime
    entries: list[dict] = field(default_factory=list)   # decisions.jsonl lines written by this pass
    open: dict[str, Tracked] = field(default_factory=dict)   # still open afterwards
    feed_from: datetime | None = None                   # oldest feed item read
    own_moves: list[str] = field(default_factory=list)  # our unproposed roster moves that cancelled something
    recompute_s: float | None = None                    # seconds the re-run after a match took (alert poll)
    deferred: bool = False                              # re-run skipped: no time left in the alert task

    def by(self, decision: str) -> list[dict]:
        return [e for e in self.entries if e["decision"] == decision]

    @property
    def recompute(self) -> bool:
        """A match or a cancellation changed what we should propose: run the agents again."""
        return bool(self.by("taken") or self.by("cancelled"))


def entry(t: Tracked, decision: str, now: datetime, at: datetime | None, note: str = "", **extra) -> dict:
    e = {"timestamp": now.isoformat(timespec="seconds"), "id": t.id, "kind": t.p.kind, "move": t.p.move,
         "title": t.p.title, "decision": decision, "at": at.isoformat(timespec="seconds") if at else None,
         "note": note, "closes_at": t.p.closes_at.isoformat() if t.p.closes_at else None, "source": "tracker"}
    e.update(extra)
    return e


def group_own_moves(evs: list[Event]) -> list[list[Event]]:
    """Our roster moves by ESPN action (topic): adds, drops, trades and IR slot moves."""
    groups: dict[str, list[Event]] = {}
    for e in evs:
        if e.kind != "slot" or IR in (e.from_slot, e.to_slot):
            groups.setdefault(e.topic_id or e.key, []).append(e)
    return sorted(groups.values(), key=lambda g: g[0].when)


def track(open_: dict[str, Tracked], evs: list[Event], slots_for, now: datetime,
          names: dict[int, str] | None = None, feed_from: datetime | None = None) -> TrackReport:
    """Match, cancel conflicts, expire. `slots_for(period)` -> our roster slots for that period (or None).

    Pure: no files, no requests beyond `slots_for`. The caller writes `entries` and saves `open`.
    """
    names = names or {}
    rep = TrackReport(now, feed_from=feed_from)
    left = dict(open_)
    cache: dict[int, dict | None] = {}

    def slots(period):
        if period not in cache:
            cache[period] = slots_for(period)
        return cache[period]

    def window(t):
        return [e for e in evs if t.start <= e.when <= min(t.end, now)]

    # 1. matches, newest proposal first: identical older proposals then cancel as the same move.
    matches = []
    for t in left.values():
        if t.p.kind == "lineup":
            m = match_lineup(t, slots(t.p.move.get("period")), window(t)) if t.p.move.get("period") else None
        else:
            m = match_roster_move(t, window(t))
        if m:
            matches.append((t, m))
    matches.sort(key=lambda tm: (tm[0].first_seen, tm[0].id), reverse=True)
    used: set[str] = set()
    for t, m in matches:
        if t.id not in left:
            continue
        if m.keys & used:
            continue
        used |= m.keys
        del left[t.id]
        when = m.when or now
        rep.entries.append(entry(t, "taken", now, when, m.note or late_note(t.p, when)))
        done = footprint(t.p)
        for o in list(left.values()):
            if not o.start <= when <= o.end:
                continue      # not open when the move happened: it expires on its own
            why = conflict(done, o.p)
            if why:
                del left[o.id]
                same = "same move as" if _same_move(o.p, t.p) else why + ":"
                rep.entries.append(entry(o, "cancelled", now, when, f"{same} {t.id} (taken)", by=t.id))

    # 2. our own roster moves that no proposal covers: they can still make open proposals impossible.
    for g in group_own_moves(evs):
        if {e.key for e in g} & used:
            continue
        when = max(e.when for e in g)
        done = event_footprint(g, names)
        for o in list(left.values()):
            if when < o.start or when > o.end:
                continue      # proposed after this move (built on the new roster), or already expired
            why = conflict(done, o.p)
            if why:
                del left[o.id]
                rep.entries.append(entry(o, "cancelled", now, when, f"{why}: our own move ({own_text(g, names)})",
                                         by="own move"))
                if own_text(g, names) not in rep.own_moves:
                    rep.own_moves.append(own_text(g, names))

    # 3. expiry, newest first (a keep re-proposed with a new id is the same decision: logged once)
    kept: dict[tuple, str] = {}
    for t in sorted(left.values(), key=lambda x: (x.first_seen, x.id), reverse=True):
        if now <= t.end:
            continue
        del left[t.id]
        same = (t.p.move.get("player_id"), t.deadline) if t.p.move.get("action") == "keep" else None
        if same in kept:
            rep.entries.append(entry(t, "cancelled", now, t.deadline, f"same move as {kept[same]}", by=kept[same]))
            continue
        if t.p.kind == "lineup":
            ok, n, misses = lineup_status(t, slots(t.p.move.get("period")))
            rep.entries.append(entry(t, "not taken", now, None, f"{ok} of {n} changes in place; "
                                     + "; ".join(misses[:4])))
        elif t.p.kind == "ir" and t.p.move.get("action") == "keep":
            pid = t.p.move.get("player_id")
            moved = [e for e in window(t) if e.player_id == pid and (
                (e.kind == "slot" and e.from_slot == IR) or e.kind in ("drop", "trade_out"))]
            if moved:
                rep.entries.append(entry(t, "not taken", now, None, f"he left IR {moved[0].when:%a %b %d %H:%M}"))
            else:
                rep.entries.append(entry(t, "taken", now, t.deadline, "left on IR through the deadline"))
                kept[same] = t.id
        else:
            late = match_roster_move(t, [e for e in evs if e.when > t.end])
            note = f"same move made after the deadline ({late.when:%a %b %d %H:%M})" if late else ""
            if feed_from is not None and feed_from > t.start:
                note = (note + "; " if note else "") + f"feed only reaches back to {feed_from:%b %d %H:%M}"
            rep.entries.append(entry(t, "not taken", now, None, note))
    rep.open = left
    return rep


def _same_move(a: Proposal, b: Proposal) -> bool:
    skip = {"period", "closes_at"}
    return a.kind == b.kind and {k: v for k, v in a.move.items() if k not in skip} == \
        {k: v for k, v in b.move.items() if k not in skip}


def own_text(g: list[Event], names: dict[int, str]) -> str:
    def nm(e):
        return names.get(e.player_id, f"player {e.player_id}")
    parts = []
    for e in g:
        if e.kind == "slot":
            parts.append(f"{nm(e)} {e.from_slot}->{e.to_slot}")
        else:
            parts.append(f"{e.kind.replace('_', ' ')} {nm(e)}")
    return f"{g[0].when:%a %b %d %H:%M}: " + ", ".join(parts)


def supersede(still_open: dict[str, Tracked], new_proposals: list[Proposal], now: datetime) -> list[dict]:
    """After a recompute: open proposals the new run no longer makes. Same move = same id, so those stay open."""
    keep = {p.id for p in new_proposals}
    return [entry(t, "superseded", now, None, "a new run after a tracked move no longer proposes it")
            for pid, t in still_open.items() if pid not in keep]


# ---------------- live wiring ----------------

def append_decisions(entries: list[dict], reports_dir: Path) -> None:
    if not entries:
        return
    reports_dir.mkdir(parents=True, exist_ok=True)
    with (reports_dir / "decisions.jsonl").open("a", encoding="utf-8") as fh:
        for e in entries:
            fh.write(json.dumps(e, sort_keys=True, default=str) + "\n")


def run_tracking(league, me, now: datetime, reports_dir: Path | None = None, cache_dir: Path = CACHE,
                 write: bool = True, topics: list[dict] | None = None) -> TrackReport:
    """One tracking pass for our team (`me.team_id`). `write=False` = dry run (nothing saved)."""
    from agents.orchestrator import REPORTS, read_decisions
    reports_dir = reports_dir or REPORTS
    topics = fetch_feed(league) if topics is None else topics
    evs = parse_events(topics, me.team_id)
    feed_from = min((datetime.fromtimestamp(t["date"] / 1000) for t in topics), default=None)
    open_ = open_proposals(reports_dir, cache_dir, read_decisions(reports_dir))
    rep = track(open_, evs, lambda per: period_slots(league, me.team_id, per), now,
                names=dict(league.player_map), feed_from=feed_from if len(topics) >= FEED_TOPICS else None)
    if write:
        append_decisions(rep.entries, reports_dir)
        save_state(rep.open, now, cache_dir)
    return rep


def finish_recompute(rep: TrackReport, new_proposals: list[Proposal], now: datetime,
                     reports_dir: Path | None = None, cache_dir: Path = CACHE, write: bool = True) -> list[dict]:
    """Close what the recompute dropped, and start tracking what it proposes (new ids)."""
    from agents.orchestrator import REPORTS
    reports_dir = reports_dir or REPORTS
    sup = supersede(rep.open, new_proposals, now)
    if write:
        append_decisions(sup, reports_dir)
        gone = {e["id"] for e in sup}
        open_ = {pid: t for pid, t in rep.open.items() if pid not in gone}
        for p in new_proposals:
            open_.setdefault(p.id, Tracked(p, now, "recompute"))
        save_state(open_, now, cache_dir)
    rep.entries += sup
    return sup


def track_and_recompute(league, me, year: int, now: datetime, refresh=None, reports_dir: Path | None = None,
                        cache_dir: Path = CACHE, can_recompute=None):
    """The alert poll's step: track; after a match or a cancellation, a new run (fresh rosters) replaces the
    proposals. Returns (TrackReport, DailyReport or None). The daily run tracks first and is its own recompute.

    `can_recompute()` (optional) is asked before the re-run: the alert task has a time limit, and a re-run that
    can't finish inside it is left to the next full run (`rep.deferred`). `rep.recompute_s` = re-run seconds."""
    import time as _time

    from agents.orchestrator import REPORTS, run_daily, write_report
    from core.run_schedule import record_full_run, set_recompute_pending
    rep = run_tracking(league, me, now, reports_dir, cache_dir)
    if not rep.recompute:
        return rep, None
    if can_recompute is not None and not can_recompute():
        rep.deferred = True
        set_recompute_pending(now, cache_dir)
        return rep, None
    t0 = _time.monotonic()
    if refresh is not None:
        league, me = refresh()
    daily = run_daily(league, me, year, now)
    daily.tracking = rep
    write_report(daily, reports_dir or REPORTS)
    finish_recompute(rep, daily.proposals, now, reports_dir, cache_dir)
    record_full_run(now, cache_dir)
    rep.recompute_s = _time.monotonic() - t0
    return rep, daily
