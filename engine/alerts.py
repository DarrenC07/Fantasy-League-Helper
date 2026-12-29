"""The alert poll on the engine (agents/live_alerts.poll, with `engine_posts` on). Read-only toward ESPN.

`Live` holds the engine's state for one poll, loaded the first time something needs it: a dropped player's best move for us
(the one the next full run would propose: same value, same id), both sides of a trade between other teams, and every
team's projected matchup total after it.
"""
from datetime import datetime

from core.league_settings import current
from core.timing import decision_window, roster_window
from engine import live, moves, store, trades, week
from engine.posts import tidy
from engine.report import players_in, report_checks


class Live:
    def __init__(self, league, me, now: datetime):
        self.lineup_win = decision_window(league, now)
        self.now, self.win = now, roster_window(league, self.lineup_win)    # after the first tip: the next game day
        self.tonight = league
        self.league = live.rosters(league, self.lineup_win)[1]      # with the moves made since tonight's first tip
        self.me = live.our_team(self.league, me)
        self._models = self._market = self._race = None

    def models(self, con) -> dict:
        if self._models is None:
            self._models = live.models(con, self.win)[0]
        return self._models

    def injuries(self, con, win=None) -> live.Injuries:
        return live.stored(con, self.now, (win or self.win).target_slate.first_tip, current().official_report)

    def drop(self, tx):
        """A player another team dropped -> agents/live_alerts.DropAlert."""
        from agents.live_alerts import ACT_NOW, CLAIM_EARLY, DropAlert, verdict
        from agents.waiver_scout import fetch_players_by_id
        got = fetch_players_by_id(self.league, [tx.player_id]) if tx.player_id else []
        if not got:
            return DropAlert(tx.team, tx.player, "UNKNOWN", note="ESPN returned no status for him")
        him, status, clears = got[0]
        a = DropAlert(tx.team, tx.player, status, clears if status == "WAIVERS" else None,
                      counts_from=self.win.closes_at if self.win.rosters_locked else None)
        if status == "ONTEAM":
            a.verdict = "gone"
            return a
        raw = self.league.espn_request.league_get(params={"view": "mTeam"})["teams"]
        a.teams, a.waiver_rank = len(raw), next((t.get("waiverRank") for t in raw if t["id"] == self.me.team_id), None)
        with store.opened() as con:
            problem = live.sync_news(con, self.league, self.now, [him.playerId], only_ours=True)
            pool = [x for x in moves.fetch_pool(self.league) if x[0].playerId != him.playerId] + [(him, status, a.clears)]
            inj = self.injuries(con)
            plan = moves.plan_live(con, self.league, self.me, self.win, self.now, pool_raw=pool, headlines=inj.news,
                                   only={him.playerId}, **self.models(con))
            news = trades.latest_news(con, {him.playerId}, self.now)
        m = next(iter(plan.result.best_by_add), None)
        if m is None:
            a.note = "Too few games this season to value him"
            return a
        a.move, a.beats = m, m.score > moves.MIN_SCORE
        used, limit = plan.acq or (0, 1)
        a.verdict = verdict(status, a.beats, bool(plan.result.healthy_on_ir), limit - used)
        a.value = tidy(f"Best use: {'drop ' + m.drop.name if m.drop else 'IR ' + m.to_ir.name if m.to_ir else 'our open spot'}. "
                   f"{m.week_gain:+.1f} this week, {m.ros_fp:+.0f} rest of season")
        p = moves.proposal(m, plan.target_period, a.clears or plan.closes_at, via_waivers=a.clears is not None, clears=a.clears)
        checks = report_checks(p, plan, inj)
        a.note = " ".join(checks + ([problem] if problem else [])).rstrip(".")
        if a.verdict in (ACT_NOW, CLAIM_EARLY):
            a.proposal = next(p for p in plan.proposals() if p.move.get("add_id") == him.playerId)
            a.proposal.why = f"{tx.team} dropped him {tx.when:%a %H:%M}. {a.proposal.why}"
            names = players_in(a.proposal)
            a.proposal.checks[:0] = checks + [f"[News] {names[pid]}: {line}" for pid, line in news.items()]
        return a

    def race(self) -> week.Race:
        """Every team's projected matchup total."""
        if self._race is None:
            with store.opened() as con:
                self._race = week.project(con, self.tonight, self.league, self.me, self.lineup_win, self.now,
                                          self.injuries(con, self.lineup_win), **self.models(con))
        return self._race

    def assess(self, trade):
        """Both sides of a trade other teams made, for agents/league_watcher.trade_flags."""
        if self._market is None:
            with store.opened() as con:
                self._market = trades.plan_live(con, self.league, self.me, self.win, self.now, suggestions=False,
                                                pool_raw=moves.fetch_pool(self.league), headlines=self.injuries(con).news,
                                                **self.models(con))
        plan = self._market
        return trades.completed(plan.market, plan.names, trade) if plan.market is not None else None
