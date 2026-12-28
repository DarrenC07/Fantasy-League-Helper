"""Text/markdown formatters shared by the scripts and the daily report. No ESPN calls."""
from tabulate import tabulate

from agents.waiver_scout import MIN_EDGE, MIN_WEEK_GAIN
from core.league_settings import current

TOP = 10


def f1(x):
    return "-" if x is None else f"{x:.1f}"


def scout_table(rep, top=TOP, tablefmt="simple") -> str:
    rows = []
    for m in rep.shown[:top]:
        v = m.add.view
        rows.append([m.add.name + (" (W)" if m.add.status == "WAIVERS" else ""), "/".join(v.eligible), v.gp,
                     f1(m.add.fp), f1(v.fpg_season), f1(v.fpg_l15), rep.days(m.add), m.drop.name,
                     f"{m.week_gain:+.1f}", f"{m.ros_delta:+.0f}", f"{m.score:+.0f}"])
    return tabulate(rows, headers=["Add", "Pos", "GP", "Exp FP/G", "Season", "L15", "Games for us",
                                   "Drop", "Week +FP", "ROS vs repl", "Score"], tablefmt=tablefmt)


TABLE_NOTE = ("(W) = on waivers: a team earlier in waiver order wins a contested claim. ROS vs repl = rest-of-season "
              "change over replacement level: each player's raw FP after this matchup (before lineup limits) minus "
              "the best free agent at a compatible position, floored at 0; add's value minus drop's.\nScore = Week + 0.5 x ROS. Exp FP/G = ESPN projection as a prior "
              "that fades with games played, blended with season and L15 (see core/projection.py).")


def scout_summary_lines(rep) -> list[str]:
    """Budget, watch list, skipped streams: shared with the daily report."""
    out = []
    if rep.blocked:
        names = ", ".join(f"{v.name} ({v.injury})" for v in rep.blocked)
        out.append(f"!! IR roster lock: {names} healthy on IR. No adds possible until activated (needs your OK).")
    out.append(f"Acquisitions this matchup: {rep.used}/{rep.limit} used, {rep.limit - rep.used} left.")
    if rep.used >= rep.limit:
        out.append("No acquisitions left this matchup. Nothing to propose.")
        return out
    span = f"periods {rep.periods[0]}-{rep.periods[-1]}" if rep.periods else "no periods left in this matchup"
    out.append(f"Scanned {rep.pool_size} FA/waiver players over {span}.")
    if rep.small:
        out.append("Watch list (under 5 GP, projection not trustworthy yet): "
                   + ", ".join(f"{m.add.name} ({m.add.view.gp} GP)" for m in rep.small[:6]))
    if rep.streams:
        s = rep.streams[0]
        out.append(f"Skipped {len(rep.streams)} one-week streams that cost more rest-of-season value than they add "
                   f"(best: {s.add.name} {s.week_gain:+.1f} this week, {s.ros_delta:+.0f} ROS).")
    return out


def recommendation(rep) -> str | None:
    if rep.worth or rep.used >= rep.limit:
        return None
    best = (f" Best: {rep.shown[0].add.name} for {rep.shown[0].drop.name}, score {rep.shown[0].score:+.0f}."
            if rep.shown else "")
    return (f"RECOMMENDATION: hold acquisitions. No move adds {MIN_WEEK_GAIN:.0f}+ FP this week or is a "
            f"{MIN_EDGE:.0f}+ FP/G upgrade over the drop.{best}")


def lineup_lines(plan, tablefmt="simple") -> list[str]:
    out = []
    if plan.switched_from is not None:
        out.append(f"None of our active players play in period {plan.switched_from}; "
                   f"planning our next game day, period {plan.target_period}.")
    head = f"Lineup for period {plan.target_period}"
    if plan.our_tips:
        head += (f" ({plan.our_tips[0]:%a %b %d}): first of our players locks {plan.our_tips[0]:%H:%M}; "
                 f"each player can still move until his own tip")
    out.append(head)
    if plan.moves:
        rows = []
        for m in plan.moves:
            tip = plan.tips_by_player.get(m.player)
            rows.append([m.player, m.from_slot, m.to_slot, f"{m.value:.1f}" if m.value else "no game",
                         f"{tip:%a %H:%M}" if tip else "-"])
        out.append(tabulate(rows, headers=["Player", "Now", "Proposed", "Exp FP", "Locks at"], tablefmt=tablefmt))
        out.append(f"Projected starters' FP: current {plan.current:.1f} -> optimal {plan.best.projected:.1f} "
                   f"(+{plan.best.projected - plan.current:.1f})")
    else:
        out.append(f"Current lineup is already optimal. Projected starters' FP: {plan.best.projected:.1f}")
    if plan.best.bench_with_games:
        out.append("Benched with a game (no slot left): " + ", ".join(plan.best.bench_with_games))
    if plan.dtd:
        out.append("Day-to-day (discounted 25%; check news before lock): " + ", ".join(plan.dtd))
    for v in plan.healthy_ir:
        out.append(f"!! {v.name} is on IR but status is {v.injury}. Auto-reactivate is OFF and the IR lock "
                   f"blocks adds/drops until he is activated. Needs your approval to move.")
    return out


def week_lines(wp, tablefmt="simple") -> list[str]:
    out = [f"Rest of matchup {wp.matchup} (periods {wp.periods[0]}-{wp.periods[-1]})" if wp.periods
           else f"Matchup {wp.matchup}: no periods left (ESPN rolls to the next matchup overnight)",
           tabulate([[p, n, f"{fp:.1f}"] for p, (fp, n) in wp.my_days.items()],
                    headers=["Period", "Our players w/ games", "Proj FP (best lineup)"], tablefmt=tablefmt),
           "", "Projected final (assumes every team starts its best lineup daily):"]
    rows = []
    for i, (team, now_pts, rest) in enumerate(wp.ranked, 1):
        tag = " <- us" if team == wp.me else (" <- opponent" if team == wp.opp else "")
        rows.append([i, team.team_name + tag, f"{now_pts:.0f}", f"{rest:.0f}", f"{now_pts + rest:.0f}"])
    out.append(tabulate(rows, headers=["#", "Team", "Now", "Rest", "Proj"], tablefmt=tablefmt))
    out.append("")
    mine = wp.total(wp.me)
    if wp.opp:
        theirs = wp.total(wp.opp)
        out.append(f"Matchup vs {wp.opp.team_name}: {mine:.0f} - {theirs:.0f} ({mine - theirs:+.0f})")
    n, gap = current().top_n_bonus, wp.cutoff_gap
    if gap is not None:
        out.append(f"Top-{n} race: we project #{wp.my_rank}; "
                   + (f"{gap:+.0f} over #{n + 1}" if wp.my_rank <= n else f"{gap:+.0f} vs #{n}"))
    return out


def matchup_line(wk) -> str | None:
    """The posts' matchup score and top-N race, one line (None without an opponent)."""
    if not wk.opp:
        return None
    race = f"; top-{current().top_n_bonus} race #{wk.my_rank} ({wk.cutoff_gap:+.0f})" if wk.cutoff_gap is not None else ""
    return f"Matchup vs {wk.opp.team_name}: {wk.total(wk.me):.0f}-{wk.total(wk.opp):.0f}{race}."


BELOW_BAR = "below the bar, informational"


def top_streams_lines(rep, week=None, short: bool = False) -> list[str]:
    """Top streaming options by this week's gain, shown even below the bar, plus our top-N cutoff gap."""
    if not rep.top_streams:
        return []
    out = []
    worth = {id(m) for m in rep.worth}
    proposed = {(p.move.get("add"), p.move.get("drop")) for p in getattr(rep, "proposals", [])}
    form = getattr(rep, "form", {})
    for m in rep.top_streams:
        if id(m) not in worth:
            tag = f" ({BELOW_BAR}" + (": fails on actual form" if id(m) in form and m.week_gain >= MIN_WEEK_GAIN
                                      and m.score > 0 else "") + ")"
        elif (m.add.name, m.drop.name) not in proposed:
            tag = " (clears the bar; ranked below the proposals on score: week + 0.5 x ROS)"
        else:
            tag = " (proposed)"
        w = " (W)" if m.add.status == "WAIVERS" else ""
        if short:
            out.append(f"{m.add.name}{w} for {m.drop.name}: {m.week_gain:+.1f} this week{tag}")
        else:
            out.append(f"{m.add.name}{w} for {m.drop.name}: {m.week_gain:+.1f} FP this week, "
                       f"{m.ros_delta:+.0f} ROS, games {rep.days(m.add)}{tag}")
    n = current().top_n_bonus
    if n and week is not None and week.ranked and week.cutoff_gap is not None:
        side = f"over #{n + 1}" if week.my_rank <= n else f"behind #{n}"
        out.append(f"Top-{n} cutoff: we project #{week.my_rank}, {week.cutoff_gap:+.0f} {side}.")
    return out


def league_lines(watch, tablefmt="simple") -> list[str]:
    """League section: schedule, standings (W + top-N weeks), close matchups, other teams' moves, flags."""
    n = current().top_n_bonus
    out = list(watch.schedule_lines) + [""]
    rows = []
    for i, r in enumerate(watch.standings, 1):
        tag = " <- us" if r.team == watch.me else ""
        wl = f"{r.wins}-{r.losses}" + (f"-{r.ties}" if r.ties else "")
        rows.append([i, r.team + tag, wl, r.h2h_wins, r.top5, f"{r.points_for:.0f}"] if n
                    else [i, r.team + tag, wl, f"{r.points_for:.0f}"])
    if n:
        out.append(f"Standings (ESPN's W-L already counts both weekly points: matchup win + top-{n} week; "
                   "tiebreak total points):")
    else:
        out.append("Standings (tiebreak total points):")
    out.append("")
    headers = ["#", "Team", "W-L", "H2H wins", f"Top-{n} wks", "PF"] if n else ["#", "Team", "W-L", "PF"]
    out.append(tabulate(rows, headers=headers, tablefmt=tablefmt))
    out.append("")
    if watch.close:
        out.append("Close matchups this week (within 10%): " + "; ".join(watch.close) + ".")
    if watch.flagged:
        out.append("**Flags:**")
        out += [f"- !! {f}" for f in watch.flagged]
    else:
        out.append("No suspicious trades or drop-to-a-friend handoffs flagged.")
    for tr, fl in watch.trades:
        if not fl:
            out.append(f"- Trade {tr.when:%a %b %d}: {tr.describe()} (nothing flagged)")
    from agents.league_watcher import verb
    if watch.recent:
        out.append("Other teams' moves (last 48h): " + "; ".join(
            f"{t.team} {verb(t)} {t.player}" for t in watch.recent[:15]))
    return out


def trade_lines(rep) -> list[str]:
    """Trade section: the fairness rule, then one line per idea (details are in its proposal)."""
    from agents.trade_analyst import FAIR_GAP, FAIR_GAP_MIN, MIN_OUR_GAIN
    out = list(rep.notes)
    out.append(f"Fair = value over replacement within {FAIR_GAP:.0%} (or {FAIR_GAP_MIN:.0f} FP) both ways; lopsided "
               f"deals are refused either direction. Ideas must add {MIN_OUR_GAIN:.0f}+ FP to our best lineup "
               f"rest of season on projection AND actual form; healthy players with 5+ GP only. "
               f"Ideas are informational: we only send offers you approve, yourself, in the ESPN app.")
    if not rep.suggestions:
        out.append("No fair trade found that helps our lineup on projection and actual form.")
    for ev in rep.suggestions:
        form = f" (form {ev.form.ros_gain:+.0f})" if ev.form else ""
        out.append(f"{ev.them.team}: give {' + '.join(ev.me.gives)}, get {' + '.join(ev.me.gets)}: us "
                   f"{ev.me.ros_gain:+.0f} ROS{form} / {ev.me.week_gain:+.1f} this week, them "
                   f"{ev.them.ros_gain:+.0f} ROS; VOR {ev.me.vor_gets:.0f} in vs {ev.me.vor_gives:.0f} out")
    return out


# ---------------- action tracking ----------------

TRACK_ORDER = ("taken", "cancelled", "superseded", "not taken")


def tracking_lines(rep, short: bool = False) -> list[str]:
    """One line per tracked decision (agents/action_tracker.TrackReport), taken first."""
    from datetime import datetime

    from core.league_settings import tz_label
    out = []
    entries = sorted(rep.entries, key=lambda e: TRACK_ORDER.index(e["decision"]))
    for e in entries:
        at = f" at {datetime.fromisoformat(e['at']):%a %b %d %H:%M} {tz_label()}" if e.get("at") \
            and e["decision"] == "taken" else ""
        note = f" ({e['note']})" if e.get("note") and not short else ""
        out.append(f"{e['decision'].upper()} `{e['id']}` {e['kind']}: {e.get('title') or e['move']}{at}{note}")
    if short and len(out) > 8:
        out = out[:8] + [f"... {len(out) - 8} more in the report"]
    if rep.own_moves and not short:
        out += [f"Our own move (no proposal): {m}" for m in rep.own_moves]
    return out
