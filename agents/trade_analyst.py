"""Trade analyst. Read-only: values trades, refuses lopsided ones, suggests fair targets. Never sends offers.

Two numbers per side, on purpose:

- **Lineup gain** (what the trade does for THAT team): best-lineup FP over the rest of the season with
  the trade minus without it, day by day through the fantasy final, slot limits and all (the scout's
  `best_week()` method). Every team is held to the league's active cap (starters + bench): a team that ends up over the cap
  drops its least useful player(s), and open spots are filled by a replacement-level free agent. So
  the side of a 2-for-1 that receives fewer players gets the freed spot at replacement value, and the
  side that receives more pays for the cut it has to make.
- **Value over replacement (VOR)**, a neutral measure: each player's raw rest-of-season FP minus the
  best free agent at a compatible position (`Replacement`, the scout's object built with this
  window). Fairness is judged on VOR: a trade is fair when the two sides' VOR are within FAIR_GAP
  (or FAIR_GAP_MIN FP). Lopsided deals are refused in EITHER direction (trades must be fair
  on value). A fair trade can still help both lineups (positional fit, consolidation).

Rest of season = from the decision window's target day through the fantasy final, every day the
matchup calendar has (playoff R2 and the final count their 14 days each). Playoff days are scaled by
PLAYOFF_WEIGHT (1.0 = a playoff day counts like any other).

Injured players: an OUT / IR player is valued at his healthy per-game FP from OUT_DELAY days out
(we can't know the real return date; the checks show his latest injury news).

Never on projection alone: every suggestion must also help our lineup with each player valued on
actual form (season/L15 blend, no ESPN prior), and is shown with game-log + news checks.
The user sends any offer themselves in the ESPN app.
"""
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import combinations

from agents.lineup_optimizer import optimize
from agents.waiver_scout import MIN_GP, Asset, Replacement, base_positions
from core.league_settings import current
from core.projection import STATUS_WEIGHT, UNAVAILABLE, form_fp, per_game_fp

OUT_DELAY = 7              # days an OUT player is assumed to miss from the target day
PLAYOFF_WEIGHT = 1.0
FAIR_GAP = 0.15            # VOR gap allowed, as a share of the bigger side...
FAIR_GAP_MIN = 60.0        # ...or this many FP (below it the gap is noise)
MIN_OUR_GAIN = 40.0        # lineup gain (ROS FP) a suggestion must give us, on projection AND form
THEIR_TOLERANCE = -20.0    # a suggestion may cost the other lineup at most this (else they won't take it)
DROP_LOOK = 4              # when over the cap, try dropping each of this many lowest-value players
SUGGEST = 5                # suggestions per run
PER_TEAM = 2               # at most this many suggestions with the same team


# ---------------- valuation context ----------------

def trade_asset(a: Asset, first: int, use_form: bool = False) -> Asset:
    """Copy of a scout Asset valued for the rest of the season.

    OUT/IR players get their healthy per-game value from `first + OUT_DELAY`. use_form = actual
    production only (season/L15 blend), no ESPN prior.
    """
    v = a.view
    if v is None:
        return replace(a)
    base = (form_fp(v) or 0.0) if use_form else per_game_fp(v)
    if v.injury in UNAVAILABLE:
        return replace(a, fp=base, available_from=max(a.available_from, first + OUT_DELAY))
    return replace(a, fp=base * STATUS_WEIGHT.get(v.injury, 1.0))


@dataclass
class Context:
    """Everything a trade evaluation needs, built once per run (and once more on actual form)."""
    weights: dict[int, float]                 # ROS period -> weight
    week: list[int]                           # this matchup's remaining periods (from the target day)
    rosters: dict[str, list[Asset]]           # team name -> all its players (IR included)
    repl: Replacement
    fill: list[Asset] = field(default_factory=list)   # replacement-level copies for open roster spots
    cap: int = field(default_factory=lambda: current().active_cap)   # IR slots are extra while OUT
    _days: dict = field(default_factory=dict, repr=False)
    _wk: frozenset | None = field(default=None, repr=False)

    @property
    def repl_fp(self) -> float:
        """Per-game value of the replacement-level free agent: who plays when an injury-prone player sits."""
        return self.fill[0].fp if self.fill else 0.0

    # ---- raw and neutral values ----
    def raw(self, a: Asset) -> float:
        """Weighted ROS FP; games after this matchup are discounted by availability (Asset.weight)."""
        wk = self._week_set
        return a.fp * sum(w * a.weight(p, ros=p not in wk) for p, w in self.weights.items()
                          if p in a.games and p >= a.available_from)

    @property
    def _week_set(self) -> frozenset[int]:
        """This matchup's periods: availability is not applied there (status + schedule are known)."""
        if self._wk is None:
            self._wk = frozenset(self.week)
        return self._wk

    def vor(self, a: Asset) -> float:
        """Raw minus replacement on the games he plays (availability discounts the margin only,
        see waiver_scout.over_replacement)."""
        return max(0.0, self.raw(a) - self.share(a) * self.repl.level(a)[0])

    def share(self, a: Asset) -> float:
        """Weighted share of his ROS games that availability leaves (1.0 this matchup, his rate after)."""
        if a.availability >= 1.0:
            return 1.0
        wk = self._week_set
        games = [(w, p) for p, w in self.weights.items() if p in a.games and p >= a.available_from]
        tot = sum(w for w, _ in games)
        return sum(w * (1.0 if p in wk else a.availability) for w, p in games) / tot if tot else 1.0

    # ---- lineup value ----
    def day_values(self, assets: list[Asset]) -> dict[int, float]:
        """Best-lineup FP per ROS period. Cached on the players who play that day and their game weights."""
        out = {}
        wk = self._week_set
        for p in self.weights:
            playing = [a for a in assets if p in a.games and p >= a.available_from and a.fp > 0]
            ros = p not in wk
            rf = self.repl_fp if ros else None
            key = frozenset((id(a), a.game_value(p, ros, rf)) for a in playing)
            if key not in self._days:
                self._days[key] = optimize([a.candidate(p, datetime.min, ros, rf) for a in playing]).projected
            out[p] = self._days[key]
        return out

    def totals(self, assets: list[Asset]) -> tuple[float, float]:
        """(weighted ROS FP, this matchup's FP) for a roster that already fits the cap."""
        days = self.day_values(assets)
        wk = set(self.week)
        return sum(v * self.weights[p] for p, v in days.items()), sum(v for p, v in days.items() if p in wk)

    def settle(self, assets: list[Asset], keep: set[str]) -> tuple[list[Asset], list[Asset]]:
        """Cut down to the cap: repeatedly drop whichever low-value player (not in `keep`) costs least."""
        assets, dropped = list(assets), []
        while len(assets) > self.cap:
            pool = sorted((a for a in assets if a.name not in keep), key=self.raw)[:DROP_LOOK]
            if not pool:
                break
            d = max(pool, key=lambda x: self.totals([a for a in assets if a is not x])[0])
            assets.remove(d)
            dropped.append(d)
        return assets, dropped

    def lineup(self, assets: list[Asset], keep: set[str] = frozenset()) -> tuple[float, float, list[Asset]]:
        """(ROS, week, dropped) for a roster: cut to the cap, open spots filled at replacement level."""
        kept, dropped = self.settle(assets, keep)
        padded = kept + self.fill[:max(0, self.cap - len(kept))]
        ros, wk = self.totals(padded)
        return ros, wk, dropped


def build_context(rosters: dict[str, list[Asset]], pool: list[Asset], ros_periods: list[int], week: list[int],
                  first: int, playoff_from_period: int | None = None, use_form: bool = False,
                  cap: int | None = None) -> Context:
    """Pure: scout Assets in, Context out (tests call this directly)."""
    weights = {p: (PLAYOFF_WEIGHT if playoff_from_period and p >= playoff_from_period else 1.0)
               for p in ros_periods}
    conv = {t: [trade_asset(a, first, use_form) for a in ps] for t, ps in rosters.items()}
    fa = [trade_asset(a, first, use_form) for a in pool]
    ctx = Context(weights, [p for p in week if p in weights], conv, Replacement())
    cap = current().active_cap if cap is None else cap
    ctx.cap = cap
    ctx.repl = Replacement.from_pool(fa, first, value=ctx.raw)
    eligible = [a for a in fa if a.status == "FREEAGENT" and a.fp > 0 and (a.view is None or a.view.gp >= MIN_GP)]
    if eligible:
        best = max(eligible, key=ctx.raw)
        ctx.fill = [replace(best, name=f"open spot {i + 1} ({best.name})", current_slot="BE")
                    for i in range(cap)]
    return ctx


# ---------------- evaluating one trade ----------------

@dataclass
class Side:
    team: str
    gives: list[str]
    gets: list[str]
    vor_gives: float
    vor_gets: float
    ros_gain: float        # lineup-marginal, weighted ROS (includes this matchup)
    week_gain: float       # lineup-marginal, rest of this matchup
    drops: list[str] = field(default_factory=list)   # cut by the cap after the trade (not before)
    open_spots: int = 0    # extra open spots after the trade (filled at replacement level)


@dataclass
class TradeEval:
    me: Side
    them: Side
    fair: bool
    verdict: str
    form: Side | None = None      # our side again, on actual form only
    missing: list[str] = field(default_factory=list)

    @property
    def gap(self) -> float:
        """VOR we get minus VOR we give (positive = we win the trade on neutral value)."""
        return self.me.vor_gets - self.me.vor_gives


def fairness(gets: float, gives: float) -> tuple[bool, str]:
    gap, big = gets - gives, max(gets, gives)
    allowed = max(FAIR_GAP_MIN, FAIR_GAP * big)
    if abs(gap) <= allowed:
        return True, f"fair: VOR {gets:.0f} in vs {gives:.0f} out ({gap:+.0f}, allowed +/-{allowed:.0f})"
    side = "against us" if gap < 0 else "in our favour"
    return False, (f"REFUSE: lopsided {side}: VOR {gets:.0f} in vs {gives:.0f} out ({gap:+.0f}, "
                   f"allowed +/-{allowed:.0f})")


def side_eval(ctx: Context, team: str, gives: list[str], gets: list[Asset]) -> Side:
    roster = ctx.rosters[team]
    out = [a for a in roster if a.name in gives]
    after = [a for a in roster if a.name not in gives] + gets
    r0, w0, d0 = ctx.lineup(roster)
    r1, w1, d1 = ctx.lineup(after, keep={a.name for a in gets})
    before_kept = len(roster) - len(d0)
    after_kept = len(after) - len(d1)
    return Side(team, [a.name for a in out], [a.name for a in gets],
                sum(ctx.vor(a) for a in out), sum(ctx.vor(a) for a in gets), r1 - r0, w1 - w0,
                drops=[a.name for a in d1 if a.name not in {x.name for x in d0}],
                open_spots=max(0, min(ctx.cap, before_kept) - after_kept))


def evaluate_trade(ctx: Context, me: str, them: str, give: list[str], get: list[str],
                   form_ctx: Context | None = None) -> TradeEval:
    """We send `give` to `them` and receive `get`. Names must be on the two rosters."""
    mine = {a.name: a for a in ctx.rosters[me]}
    theirs = {a.name: a for a in ctx.rosters[them]}
    missing = [n for n in give if n not in mine] + [n for n in get if n not in theirs]
    if missing:
        raise LookupError(f"not on the rosters: {', '.join(missing)}")
    s_me = side_eval(ctx, me, give, [theirs[n] for n in get])
    s_them = side_eval(ctx, them, get, [mine[n] for n in give])
    fair, verdict = fairness(s_me.vor_gets, s_me.vor_gives)
    ev = TradeEval(s_me, s_them, fair, verdict)
    if form_ctx is not None:
        fm = {a.name: a for a in form_ctx.rosters[them]}
        ev.form = side_eval(form_ctx, me, give, [fm[n] for n in get])
    if fair and s_me.ros_gain <= 0:
        ev.verdict += f"; but it does not help our lineup ({s_me.ros_gain:+.0f} ROS)"
    elif fair and ev.form is not None and ev.form.ros_gain <= 0:
        ev.verdict += f"; helps on projection only (actual form {ev.form.ros_gain:+.0f} ROS)"
    return ev


# ---------------- suggestions ----------------

def shapes(mine: list[Asset], theirs: list[Asset]):
    """(give, get) name lists: 1-for-1, 2-for-1 and 1-for-2."""
    for a in mine:
        for b in theirs:
            yield [a.name], [b.name]
    for a, a2 in combinations(mine, 2):
        for b in theirs:
            yield [a.name, a2.name], [b.name]
    for a in mine:
        for b, b2 in combinations(theirs, 2):
            yield [a.name], [b.name, b2.name]


def suggest(ctx: Context, me: str, form_ctx: Context | None = None, teams: list[str] | None = None,
            limit: int = SUGGEST, per_team: int = PER_TEAM, budget: int = 60) -> list[TradeEval]:
    """Fair trades that help our lineup on projection AND actual form, best first.

    Cheap filter first (VOR fairness, and each player must matter: VOR > 0 on both sides), then the
    `budget` most promising per team (by our raw upgrade per game) get the full lineup evaluation.
    """
    vor = {a.name: ctx.vor(a) for ps in ctx.rosters.values() for a in ps}
    fp = {a.name: a.fp for ps in ctx.rosters.values() for a in ps}
    out = []
    for team in teams or [t for t in ctx.rosters if t != me]:
        cands = []
        mine = [a for a in ctx.rosters[me] if suggestable(a)]
        for give, get in shapes(mine, [a for a in ctx.rosters[team] if suggestable(a)]):
            vg, vi = sum(vor[n] for n in give), sum(vor[n] for n in get)
            if min(vor[n] for n in give + get) <= 0 or not fairness(vi, vg)[0]:
                continue
            # Consolidation/upgrade signal: best incoming per-game value over best outgoing.
            cands.append((max(fp[n] for n in get) - max(fp[n] for n in give), give, get))
        cands.sort(key=lambda c: -c[0])
        team_out = []
        for _, give, get in cands[:budget]:
            ev = evaluate_trade(ctx, me, team, give, get)
            if ev.me.ros_gain < MIN_OUR_GAIN or ev.them.ros_gain < THEIR_TOLERANCE:
                continue
            if form_ctx is not None:
                ev = evaluate_trade(ctx, me, team, give, get, form_ctx)
                if ev.form.ros_gain < MIN_OUR_GAIN:
                    continue
            team_out.append(ev)
        team_out.sort(key=lambda e: -score(e))
        seen, best = set(), []
        for ev in team_out:  # one deal per target: variants of the same ask are noise
            key = frozenset(ev.me.gets)
            if key not in seen:
                seen.add(key)
                best.append(ev)
        out += best[:per_team]
    out.sort(key=lambda e: -score(e))
    return out[:limit]


def suggestable(a: Asset) -> bool:
    """Suggestions use healthy players with a real sample only: an OUT player's value rests on a guessed
    return date, and under MIN_GP games it rests on the projection (never act on projection
    alone). Named trades can still include anyone."""
    v = a.view
    return v is None or (v.injury not in UNAVAILABLE and v.gp >= MIN_GP)


def score(ev: TradeEval) -> float:
    """Ours first, but a deal the other side also likes is far more likely to happen."""
    return ev.me.ros_gain + 0.5 * min(ev.them.ros_gain, 0.0) + 0.25 * max(ev.them.ros_gain, 0.0)


# ---------------- proposals + text ----------------

def describe(ev: TradeEval) -> str:
    return f"give {' + '.join(ev.me.gives)}, get {' + '.join(ev.me.gets)}"


def eval_lines(ev: TradeEval, rank: dict[str, int] | None = None) -> list[str]:
    m, t = ev.me, ev.them
    out = [ev.verdict,
           f"Our lineup: {m.ros_gain:+.0f} FP rest of season, {m.week_gain:+.1f} this matchup"
           + (f" (actual form: {ev.form.ros_gain:+.0f} ROS)" if ev.form else ""),
           f"{t.team} lineup: {t.ros_gain:+.0f} FP rest of season, {t.week_gain:+.1f} this matchup"
           + (f" (#{rank[t.team]} in standings)" if rank and t.team in rank else "")]
    for s in (m, t):
        if s.drops:
            out.append(f"{s.team} must cut {', '.join(s.drops)} to stay at {current().active_cap} active")
        if s.open_spots:
            out.append(f"{s.team} gains {s.open_spots} open roster spot(s), valued at replacement level")
    return out


def trade_move(ev: TradeEval, ids: dict[str, int], win, closes_at) -> dict:
    from agents.waiver_scout import stamp
    return stamp({"with": ev.them.team, "give": ev.me.gives, "give_ids": [ids.get(n) for n in ev.me.gives],
                  "get": ev.me.gets, "get_ids": [ids.get(n) for n in ev.me.gets]}, win, closes_at)


def to_proposal(ev: TradeEval, ids: dict[str, int], win, checks: list[str], rank=None):
    """kind='trade' Proposal. Valid for this decision window only (its numbers are re-run daily)."""
    from agents import adjustments
    from core.proposal import Proposal
    m = ev.me
    adj = adjustments.why(*m.gives, *m.gets)
    return Proposal(
        kind="trade",
        move=trade_move(ev, ids, win, win.closes_at),
        title=f"TRADE with {ev.them.team}: {describe(ev)}",
        why=f"Lineup gain {m.ros_gain:+.0f} FP rest of season on projection"
            + (f", {ev.form.ros_gain:+.0f} on actual form" if ev.form else "")
            + f". {ev.verdict}." + (f" ROS adjusted for {adj}." if adj else ""),
        week_fp=round(m.week_gain, 1), ros_fp=round(m.ros_gain),
        give_up=f"{', '.join(m.gives)} (VOR {m.vor_gives:.0f} FP)"
                + (f"; we must also cut {', '.join(m.drops)}" if m.drops else ""),
        closes_at=win.closes_at,
        how=trade_how(),
        checks=eval_lines(ev, rank)[1:] + checks,
    )


def trade_how() -> str:
    s = current()
    if s.trades_immediate:
        rule = ("Trades process immediately in this league (no review, no vetoes), so confirm separately right "
                "before sending.")
    else:
        rule = (f"Trades have a {s.trade_review_hours}-hour review period"
                + (f" ({s.trade_veto_votes} veto votes block one)" if s.trade_veto_votes else "")
                + "; confirm separately right before sending.")
    dl = f" Deadline {s.deadline_text}." if s.trade_deadline else ""
    return f"Send the offer yourself in the ESPN app. {rule}{dl}"


# ---------------- ESPN adapter + agent entry point ----------------

@dataclass
class TradeReport:
    suggestions: list[TradeEval] = field(default_factory=list)
    proposals: list = field(default_factory=list)
    ctx: Context | None = field(default=None, repr=False)
    form_ctx: Context | None = field(default=None, repr=False)
    ids: dict[str, int] = field(default_factory=dict, repr=False)
    rank: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def league_contexts(league, year: int, win, now: datetime, pool: list[Asset] | None = None):
    """(projection Context, actual-form Context, name -> playerId) for the live league."""
    from agents.waiver_scout import asset_from_player, fetch_pool, matchup_periods
    from core.schedule import matchup_calendar

    first = win.target_period
    cal = matchup_calendar(league)
    final = max((p for ps in cal.periods_by_matchup.values() for p in ps), default=first) if cal else first + 120
    playoff_p = cal.periods(cal.playoff_from)[0] if cal and cal.playoff_from and cal.periods(cal.playoff_from) else None
    week, _, _ = matchup_periods(league, win, now)
    rosters, ids = {}, {}
    for t in league.teams:
        rosters[t.team_name] = [asset_from_player(p, year) for p in t.roster]
        ids |= {p.name: p.playerId for p in t.roster}
    if not pool:
        pool = [asset_from_player(p, year, status) for p, status, _ in fetch_pool(league)]
    periods = list(range(first, final + 1))
    ctx = build_context(rosters, pool, periods, week, first, playoff_p)
    fctx = build_context(rosters, pool, periods, week, first, playoff_p, use_form=True)
    return ctx, fctx, ids


def run_trades(league, me, year: int, win, now: datetime, pool: list[Asset] | None = None,
               standings=None, detail: int = 3, contexts=None) -> TradeReport:
    """`contexts`: (ctx, form_ctx, ids) from league_contexts(), when the caller already built them."""
    from agents.news_monitor import check_lines

    rep = TradeReport()
    if not current().before_deadline(now):
        rep.notes.append(f"Trade deadline ({current().deadline_text}) has passed.")
        return rep
    rep.ctx, rep.form_ctx, rep.ids = contexts or league_contexts(league, year, win, now, pool)
    if standings:
        rep.rank = {r.team: i for i, r in enumerate(standings, 1)}
    rep.suggestions = suggest(rep.ctx, me.team_name, rep.form_ctx)
    top = rep.suggestions[:detail]
    pids = {rep.ids[n] for ev in top for n in ev.me.gives + ev.me.gets if n in rep.ids}
    info = {}
    if pids:
        got = league.player_info(playerId=list(pids), include_news=True)
        info = {p.name: p for p in (got if isinstance(got, list) else [got])}
    for ev in top:
        checks = []
        for who, names in (("Out", ev.me.gives), ("In", ev.me.gets)):
            for n in names:
                if n in info:
                    checks += [f"[{who}: {n}] {line}" for line in check_lines(info[n], year, win.stats_final_through, now)]
        rep.proposals.append(to_proposal(ev, rep.ids, win, checks, rep.rank))
    return rep


def team_by_player(ctx: Context, name: str) -> str | None:
    return next((t for t, ps in ctx.rosters.items() if any(a.name == name for a in ps)), None)


# ---------------- league watcher hook: lineup-marginal value of a completed trade ----------------

def assess_completed(ctx: Context, trade) -> dict[str, Side] | None:
    """Each side's VOR and lineup gain for a trade that already happened (rosters are post-trade).

    Rebuilds each team's pre-trade roster from its current one (minus what it received, plus what it
    sent). Returns None when a traded player is no longer on any roster (dropped since): the watcher
    then falls back to raw values.
    """
    by_name = {a.name: a for ps in ctx.rosters.values() for a in ps}
    players = [p for _, _, p in trade.moves]
    if any(p not in by_name for p in players):
        return None
    out = {}
    for t in trade.teams:
        if t not in ctx.rosters:
            return None
        got, sent = trade.received(t), trade.sent.get(t, [])
        now_roster = ctx.rosters[t]
        before = [a for a in now_roster if a.name not in got] + [by_name[p] for p in sent]
        r0, w0, _ = ctx.lineup(before)
        r1, w1, _ = ctx.lineup(now_roster, keep=set(got))
        out[t] = Side(t, sent, got, sum(ctx.vor(by_name[p]) for p in sent), sum(ctx.vor(by_name[p]) for p in got),
                      r1 - r0, w1 - w0)
    return out


__all__ = ["Context", "Side", "TradeEval", "build_context", "evaluate_trade", "suggest", "fairness",
           "run_trades", "assess_completed", "base_positions"]
