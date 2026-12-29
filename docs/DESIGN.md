# Fantasy League Helper: design

This document describes how the system is built and why. It is written for someone reading the code
for the first time. The README covers setup and usage.

## What it does

Fantasy League Helper is decision support for an ESPN head-to-head **points** league in fantasy
basketball. Every day, before lineups lock, it works out which moves would raise the user's score:
lineup changes, add/drop pairs, injured-reserve (IR) activations, and trades. It writes each move up as
a proposal with the reasoning, the projected point impact this matchup and for the rest of the season,
what the move gives up, and the deadline for making it.

It never writes to ESPN. The user makes every move manually in the ESPN app, and the system records the
decision. That boundary is deliberate: the system can be wrong, and a person who sees the reasoning can
catch it.

## Architecture

```
            ESPN (espn-api + raw league endpoints)      RotoWire / NBC Sports pages
                            |                                     |
                     core/  (data + pure models)          agents/web_news.py
                            |                                     |
    league_settings ── timing ── run_schedule ── projection ── availability ── consistency ── schedule
                            |
                     agents/  (each returns data: Proposals or a report object)
   lineup_optimizer · waiver_scout · ir_options · trade_analyst · league_watcher
   news_monitor · news_digest · adjustments · live_alerts · action_tracker
                            |
                agents/orchestrator.py  (runs them in order, renders the report)
                            |
          scripts/  (command-line entry points; they only format)
     daily.py → reports/YYYY-MM-DD.md + .proposals.json → Discord
     game_night.py (post-final run, pre-lock re-checks) → same report → Discord
     alerts.py (5-minute poll + action tracking) → Discord
     decide.py, track.py → reports/decisions.jsonl
```

- **`core/`** holds the data layer and the pure models: league settings, scoring, the player view,
  projection, consistency, availability, the matchup calendar, game-night timing, proposals and
  notifications. Nothing in `core/` decides anything.
- **`agents/`** each answer one question (what lineup, which add, which trade, what changed in the
  league) and return data. The orchestrator runs them in a fixed order and renders one Markdown report.
- **`scripts/`** are thin entry points. Because agents return data instead of printing, the morning
  report, the command-line tools and the live alerts share one code path and produce the same numbers
  and the same proposal ids.
- **`engine/`** is the rebuilt valuation, described in the "Engine rebuild" sections. With `engine_posts` on, every
  full run and alert comes from it (see "Engine rebuild: posts and alerts"); the agents above are the fallback.

## League settings

The code doesn't hardcode league rules. `core/league_settings.py` builds a `LeagueSettings` object once
per run from the league's ESPN settings:

| Setting | ESPN source |
| --- | --- |
| Points per stat | `scoringSettings.scoringItems` (stat ids mapped to box-score abbreviations) |
| Starting slots, bench size, IR slots | `rosterSettings.lineupSlotCounts` |
| Active roster cap | starters + bench |
| Trade deadline, review period, veto votes | `tradeSettings` |
| Playoff teams | `scheduleSettings.playoffTeamCount` |
| Acquisition limit (per matchup or per scoring period) | `acquisitionSettings` |
| Matchup calendar | `scheduleSettings.matchupPeriods`, `status.finalScoringPeriod` |

Two options aren't in ESPN's API, so they live in an optional `league.toml`:
`weekly_top_n_bonus` (some leagues award an extra point for finishing in the top N of the week's
scoring; off by default) and `timezone` (for report times and alert hours; default US/Eastern). The same
file holds the rebuilt engine's switches, all off by default: `engine_posts`, `official_report`,
`absence_curve` and `engine_sections`.

The user's team is found from the login: the SWID cookie in `.env` is matched against each team's
owners. `ESPN_TEAM_ID` overrides it for co-managed teams.

Pure helpers such as `fantasy_points()` read the run's active settings. Unit tests run against ESPN's
standard points league by default, and `tests/test_league_settings.py` builds settings for a league with
different scoring, slots, limits and trade rules to show that the agents follow them.

## Valuation

### Fantasy points, not real points

In a points league, real points per game is a poor guide. With ESPN's standard points scoring, a missed
field goal or free throw costs a point, a turnover costs two, and steals and blocks are worth four. A
low-usage defender can outscore a volume shooter. Every number in the system is fantasy points (FP)
under the league's own scoring, computed from box scores.

Players are judged on their game-by-game FP, not averages alone. `core/consistency.py` reports the
median, a typical range, the share of useful games, the bust rate, and the coefficient of variation, and
compares the last five games' minutes with the season's.

### Projection: ESPN's projection as a fading prior

ESPN's preseason-style projection can be badly stale. Early in one season, Rudy Gobert was projected
at 34.3 FP per game while averaging 23.7 after 22 games. So the projection is only a prior:

```
form     = 0.6 × season FP/G + 0.4 × last-15 FP/G
expected = w × ESPN projection + (1 − w) × form,   w = 5 / (5 + games played)
```

At 22 games the projection carries 19% of the weight. Injury status scales a scheduled game: OUT counts
as zero, day-to-day as 0.75.

No move is proposed on projection alone. A streaming add must clear the bar twice: once on the blended
projection and once with both players valued on actual form only (season and last-15 FP/G, no ESPN prior).
A free agent with a handful of games and a generous preseason projection can look like a stream on the
blend while his real production says otherwise; a live run caught exactly that case. Trade suggestions
must also help on actual form, and every proposal carries game-log and news checks.

### Marginal lineup gain

A player is worth what he adds to the **best possible lineup**, not his raw total. Adding a good player
on a night when every starting slot is already filled by better players adds nothing. For each day,
the lineup optimizer solves slot assignment as a maximum-weight bipartite matching (players to slots,
with position eligibility), using SciPy's `linear_sum_assignment`. A move's value this matchup is the
best lineup's total with the move minus without it, summed over the remaining days. Players whose game
has started keep their slot.

### Replacement level

Rest-of-season value is measured against **replacement level**: the best free agent who shares a base
position (PG, SG, SF, PF, C) and has a real sample of games. A player who is only as good as someone
available for free is worth nothing to keep. Dropping a player costs his rest-of-season FP over that
level; adding one gains his FP over it. The same `Replacement` object is built once per run and used
by the scout, the IR options and the trade analyst.

### Availability and adjustments

Rest-of-season value also depends on how many games a player will actually play.
`core/availability.py` estimates it:

- **Availability**: this season's games played over team games, blended with last season's rate as a
  prior (`w = team games / (team games + 41)`), floored at 70%. It discounts only the player's
  **margin over replacement**, because on nights he sits a bench or replacement player fills the slot.
  Discounting his whole value instead made a 35 FP/G player look worse than a free agent and inflated
  trade gains about sevenfold. A live check caught that first version, and tests now cover it.
- **Role multipliers** (temporary, with an expiry): news of a starting role, a bench role, a minutes
  limit or a trade sets a multiplier, but its size always comes from the game log (games since the news
  versus the form before it, shrunk toward 1 when there are few games), never from the headline.
- **Rest patterns**: one-game absences on the second night of back-to-backs, after playing the first
  night, read from the player's own game log and "(rest)" news. Future second nights are weighted by the
  chance he sits.

The adjustments are applied to the shared player asset, so every agent sees the same numbers.

### Trades

The trade analyst simulates the rest of the season day by day, with and without the trade, through the
fantasy final, under the league's active roster cap. A team that ends up over the cap drops its least
useful player, and a team that ends up under it fills the open spot with a replacement-level free agent,
so a 2-for-1 values the freed roster spot. Two numbers per side:

- **Lineup gain**: what the trade does for that team's best lineup over the rest of the season.
- **Value over replacement (VOR)**: a neutral measure used for fairness. A trade is fair when the two
  sides' VOR are within 15% (or 60 FP). Lopsided deals are refused in either direction.

Suggestions must be fair, add at least 40 FP to the user's lineup on projection and on actual form, and
not cost the other team's lineup much, since a deal the other side dislikes won't happen.

## Timing

NBA games are played at night. A day's stats aren't final until its last game ends, which can be after
midnight Eastern. Two locks, both read from ESPN (`rosterLocktimeType`, `lineupLocktimeType`), close a day:

- **Lineup**: with individual locking, each player can be started or benched until his own tip-off.
- **Rosters**: with the first-game lock, adds, drops, IR moves and trades lock for the whole league at the day's first
  tip-off, whoever plays in it. Made later they still go through, but count from the next game day. Checked on ten weeks
  of league activity: 417 such moves were made after a first tip and none counted that day, IR moves and trades included.
  ESPN charges the add to the matchup of the day it counts from.

`core/timing.py:decision_window()` turns the league's pro schedule into three facts every agent starts from:

- `stats_final_through`: the last day whose stats are complete (never judge a player on a half-finished
  night);
- `target_period`: the day the decisions are for;
- `closes_at`: that day's first tip-off, the deadline every proposal states.

`roster_window()` gives the same facts for adds, drops, IR moves and trades. Until the first tip it is the same window.
After it, it is the next game day's: today's games don't count for the move, that day's first tip is its deadline, and on
a matchup's last evening the plan covers the next matchup, with that one's acquisition budget. With any other
`rosterLocktimeType` both windows stay the same.

While games are live the window has a fourth phase. Once every game of the night has tipped, nothing about
that day can change, but its stats are still partial: the window then targets the next game day (deadline =
its first tip) and still judges players only on stats through the day before. Without it, proposals made
late in the evening carried a deadline that had already passed. As a last guard, a run never sends a
proposal whose deadline is in the past, and an add only counts games that haven't tipped yet.

The projected weekly totals use ESPN's live score for points already scored. A starter whose game is in
progress also adds his projection times the share of the game still to play; counting him as zero made
whichever team had more players mid-game look worse, and moved the weekly top-N race by over 150 points
in an hour.
The matchup calendar (`core/schedule.py`) maps ESPN's matchup units (calendar weeks) to scoring days,
including an All-Star week folded into its neighbour and two-week playoff rounds. It is checked against
ESPN's own matchup ids, and falls back to a simple "ends Sunday" rule if they disagree.

## Scheduled runs

Every full run is the same flow (`orchestrator.run_tracked`): action tracking first, then every agent,
then the report and a Discord post. Tracking first means a move the user made since the last run is
logged and its proposal closed before new proposals are written. Three times a day are covered:

- **Morning report**, at a fixed hour.
- **Post-final run**: once the last game of the night is estimated final (`timing`) and not before 01:30
  in the league's time zone, so the next day's proposals rest on complete stats. On the last night of a
  matchup ESPN keeps the old matchup current until an overnight rollover, while the decision window
  already targets the next matchup's first day; the run waits for the rollover (and leaves the day to the
  morning report if it doesn't come in time), because every agent reads the current matchup.
- **Pre-lock re-checks**: 45 minutes before each cluster of tip times (tips within 30 minutes of a
  cluster's first tip share one check), so a late scratch or a half-made lineup is caught before those
  players lock. `core/run_schedule.py` builds the plan from the pro schedule.

One five-minute due check runs whichever is due (the latest due run; older missed ones are skipped,
and a run is skipped when another full run happened in the previous 15 minutes). It caches the plan
and only loads the league to rebuild it every few hours or to run. When the alert poll's re-run after
a tracked move wouldn't fit in what's left of its task's time limit, it marks a re-run pending and the
next due check does it. The alert poll also asks for a re-run when one of the user's players changes injury
status, so the lineup and IR proposals follow the news within minutes. A pre-lock re-check posts to Discord
only when its proposal ids, loud warnings or tracked moves differ from the last post; otherwise it only
writes the report. The day's first re-check is the last call: it is posted once more, even with nothing new, while an add,
drop or IR move is open. Later re-checks are about the lineup only. Every entry point retries the league load on network errors (a PC that just woke often
has no network for a minute) and never marks a run as started before ESPN answered. Nothing is executed:
every run only proposes.

## Agents

| Agent | Question it answers | Output |
| --- | --- | --- |
| Lineup optimizer | Who starts on the target day? | lineup proposal |
| Waiver / streaming scout | Which add/drop pairs raise this matchup's total, within the acquisition limit? | add/drop proposals, top streaming options |
| IR options | An injured player is returning: who do we drop or swap, or do we keep him on IR? | one proposal per option |
| Trade analyst | Which fair trades help, and is a named trade fair? | trade proposals (with an extra confirmation step) |
| League watcher | Standings, the week's projected totals for every team, other teams' moves, suspicious trades | report lines only |
| News monitor / digest | What's new and urgent for our players, the opponent and top free agents? | report section, alert lines |
| Live alerts | Did anything happen in the league in the last few minutes? | Discord messages, ready-made proposals |
| Action tracker | Which open proposals did the user actually make in ESPN? | decision-log lines (taken / not taken / cancelled / superseded) |

The league watcher flags trades between other teams that look off: a large value gap, the same two teams
trading again, a deadline deal, a team outside the playoff spots giving away value, a player flipped
right after being picked up, a short-term loan, and trades between teams in a close matchup. It also
flags a drop followed by another team adding the player soon after. Flags are information for the user;
the system can't act on other teams' moves.

## Real-time alerts and news

A scheduled poll runs every five minutes during the day. It reads the league's raw activity feed
(espn-api's activity view drops the receiving team of a trade, so the raw messages are parsed directly),
diffs it against saved ids, and posts each new add, drop and trade to Discord. When another team drops a
player, the alert reads his actual status (free agent, or on waivers until a given time) and the user's
current waiver position, values him against the user's cheapest drop, and marks him **ACT NOW** or
**CLAIM EARLY** with a ready-made proposal when he is an upgrade.

Player news comes from ESPN, RotoWire and NBC Sports. Items are matched to players by normalized name,
de-duplicated across sources, tagged (injury, role, trade, rest), and stored as a headline and a short
summary only. The system also watches for changes no news item reports: a player's NBA team changing in
ESPN's data, and injury status changes such as a return date that passes while the player is still out.
Return days skip dates that have passed (a player can return, play, then sit again, and an old "next
chance Thursday" must not come back), read one-game absences with a stated reason ("resting Monday",
"injury management on a back-to-back") as a return the next day, and snap to the player's next actual
game. When one of the user's injured-reserve players is upgraded from out, the alert says so loudly: with
the league's IR roster lock, every add is blocked until he is activated. ESPN attaches slate previews and
columns to every player they mention; news checks keep an ESPN item only when the player is named in its
headline or first sentence.

## Action tracking

The system never writes to ESPN, so it learns what the user did by reading. Each alert poll and each
daily run reads the league's activity feed (adds, drops, trades, and lineup/IR slot moves, which ESPN
logs as their own message type with the from/to slot and the scoring period) and keeps only the user's
team, matched by team id. Proposals come from the last week's proposal files plus a small state file,
because a re-run can rewrite a day's file.

- **Matching** is per kind: an add/drop needs both halves (within a few hours of each other); an IR
  activation needs the player leaving the IR slot plus the drop or the swap; a trade needs one ESPN trade
  item with exactly the proposed players on each side; a lineup is read from that day's roster slots
  (anyone in a starting slot counts as starting, since who starts is what scores), timestamped by the
  user's latest lineup move for those players. Only moves between the proposal's creation and its
  deadline (plus a short grace, longer for waiver claims) count.
- **Not taken**: past the deadline with no match. If the same move shows up later, the log says when.
  "Keep on IR" is taken when the player is still on IR at the deadline.
- **Conflicts**: after a match, open proposals that share its drop or add, involve a player who just
  left the roster, concern the same returning IR player, or fill the same lineup day are cancelled. The
  user's own moves that no proposal covers cancel conflicts the same way. Several proposals can be the
  same move with different date-scoped ids: the newest is taken, the rest are cancelled as the same move.
- **Recompute**: after a match or a cancellation, the agents run again on fresh rosters and replace the
  day's proposals (new ids). Open proposals that run no longer makes are logged as superseded.

Every line goes to the gitignored decision log next to the user's approve/reject decisions, with the
time the move happened.

## Hosting

Every scheduled entry point is a one-shot script, so anything that can start a command every few minutes
can drive the system. Two ways are provided:

- **Windows Task Scheduler** (the original setup): a morning report task, the five-minute alert poll and
  the five-minute game-night due check. A sleeping PC skips night runs; an optional task wakes it once a
  night for the post-final run. A task can wake the PC only if Windows' power plan allows wake timers.
- **`scripts/scheduler.py`**: one long-running process with the same three jobs and cadences, for a Linux
  VM, a container (`deploy/Dockerfile`, `deploy/docker-compose.yml`) or systemd
  (`deploy/fantasy-helper.service`). Each job runs in its own thread, one instance at a time, with a
  ten-minute limit. A morning report missed while the host was down runs once if the host is back within
  six hours. Because the scripts use machine-local time and the league's time zone only for labels, the
  runner refuses to start when the host's zone differs from the league's.

A full engine run needs about 650 MB of memory at its peak and an alert poll can run beside it, so a host should have 2 GB.

State a host must carry: `cache/` (the engine's store, seen ids, snapshots, run state), `reports/` (proposals and the decision
log), `.env` and `league.toml`. None of them is in git or in the image; they are mounted.

## Engine rebuild: data foundation

The valuation code above grew agent by agent, with hand-set constants that were never checked against outcomes.
A replacement engine (`engine/`) is being built from measured data, one phase at a time; the agents keep running
until each new piece beats the piece it replaces. The first phase is the data it learns from.

- **Store**: one SQLite file, `cache/engine.db` (`engine/store.py`). Every write is an upsert keyed on ESPN's own
  ids, so a backfill or a recorder run can repeat without duplicating rows. Stat lines are stored by stat name and
  scored at read time under the league's current rules; no fantasy points are frozen in, except ESPN's own
  per-game total, kept as a cross-check (our scoring matched it on every game of the current season).
- **Backfill** (`engine/backfill.py`, `scripts/backfill.py`): per-game box scores for four seasons (the league
  endpoint serves this season and last; ESPN's public season endpoint serves older ones), NBA results from ESPN's
  public scoreboard, every fantasy team's slots for every past scoring period, the whole league activity feed,
  matchup scores per day, and news. A team's daily points equal the box-score points of the players in its
  starting slots on every team-day checked, so lineups can be replayed exactly.
- **Recorder** (`engine/recorder.py`): ESPN doesn't keep history of injury tags, expected return dates, ownership
  or its projections, so they can only be learned from the day recording starts. Twice per game day, idempotent:
  a pre-lock snapshot 75 minutes before the first tip (tags and player prop lines as they stood when lineups were
  set) and a post-final snapshot once `decision_window()` says the day's stats are final (box scores, lineups,
  feed, scores, standings, news). Tag changes between snapshots become dated events. The five-minute game-night
  check ticks it; the plan is cached, so the check loads the league only to rebuild the plan or to record.
- **Betting lines**: ESPN's public scoreboard shows spreads, totals and moneylines only until tip-off, so the
  pre-lock snapshot records them (`game_odds`); they are a candidate signal for blowout risk (minutes lost late).
- **News** from ESPN, RotoWire and NBC keeps one row per source item (headline and a short summary only); a later
  copy of the same story from another source points at the first report, so "first known at" is measurable.

## Engine rebuild: backtest harness

Every factor in the new engine has to earn its place on outcomes it was not fitted on. The harness
(`engine/history.py`, `engine/backtest.py`, `scripts/backtest.py`) replays the season game by game.

- **Point-in-time view.** `History` loads every regular-season and Cup box score once and scores it under the
  league's rules (as last read from ESPN; the recorder caches them so replays run offline). A model sees only a
  `View`: the games of days up to a cut-off, never the day it predicts. A day's stats count once the day is over,
  as in `decision_window()`.
- **Two horizons.** Next day (stats through the day before the game: daily lineups and adds) and week ahead
  (stats through the Sunday before the matchup week: weekly add/drop and rankings). At the week horizon only
  absences already running at the cut-off are known.
- **Rolling origin.** Folds are matchup weeks. Before week k a model may fit on earlier weeks only, then predicts
  week k. The last two complete weeks of the current season are a final holdout, opened at most once per phase
  (the opening is recorded in the store, one key per replay type). It won't open while a finished week is missing
  from the store (a skipped snapshot would shift the holdout to older weeks). Earlier seasons can be scored too, for
  more validation weeks.
- **Games outside the fantasy calendar** (Cup final, play-in, All-Star) have no scoring period and no box scores.
  They are left out of the team schedule: kept, they would read as a game every player of both teams missed.
- **Measures**, each with a 90% bootstrap interval (players resampled; ranking: weeks resampled) and as a paired
  difference from the baseline on the same draws: per-game error, bias (actual minus predicted), weekly-total
  error, ranking accuracy (same-week player pairs ordered right by weekly total, all players and the 200 most
  relevant), 80% range coverage, and bias per subgroup known before tip-off (back from an absence, star teammate
  out, traded, rookie, starter, bench). Outcomes are conditional on playing; whether a player plays is scored
  separately once enough tagged weeks are recorded.
- **Scoreboard.** Every run is stored (`backtests` table) with its hypothesis note; `engine/scoreboard.py` turns
  them into one HTML page (leaderboard, targets, error by week, bias by subgroup, experiment log), written to a
  private folder.
- **Baselines** (validation weeks of the current season, next day): season average 9.91 FP per-game error, bias
  +0.69 FP/game, weekly-total error 25.8%, 80% range coverage 65%. Recent form alone (last 10) does not beat it.
  A star teammate being out leaves the season average 2.4 FP/game short.

## Engine rebuild: projection engine

`engine/projection.py` gives every player-game one projection that later decisions read: expected fantasy points
if he plays, expected minutes, and an 80% range. Whether he plays is a separate piece. Every factor below was kept
only after it beat the previous model by more than the noise (90% bootstrap interval of the paired difference
excludes 0) on 30 validation weeks (this season and last), at both horizons, without hurting bias or range
coverage. Every hypothesis tried, kept or not, is in the scoreboard's experiment log.

- **Points per minute x minutes.** The per-minute rate is this season's rate shrunk toward a prior worth 300
  minutes, plus 20% of the last-5-games rate. The prior is the player's own rate from last season when he has one
  (skill travels with a player), mixed with the league rate by how many minutes back it.
- **Minutes** blend the season average (30%), the last 10 games (50%) and the last 3 (20%): a role change shows up
  within a few games instead of weeks.
- **Star teammate out** (a teammate averaging 30+ FP sits): the player's own split without him, measured against
  games with him so a long absence already in the averages is not counted twice, shrunk toward +10% and applied at
  half strength.
- **Return ramp**: x0.9 for the first three games after missing three or more straight team games.
- **Range**: quantiles of the model's own past errors (scaled by the square root of the projection), learned
  walk-forward from games already scored. The player's own game-to-game spread was too narrow (about 70% coverage
  for an 80% range); the learned range covers 78-79%.
- **Tried and rejected** (no gain beyond noise, or worse): full-strength teammate bump, several stars' bumps
  compounded, a lower star threshold, position-aware teammate priors, more per-minute recency, a faster minutes
  trend for rookies, a longer ramp after long absences, and walk-forward bias corrections per group. The last
  removed subgroup bias but raised the per-game error: fantasy points are right-skewed, so pulling projections up
  to the mean costs absolute error. A minutes reset for players who change NBA teams (projecting minutes from games
  with the new team only) was tested after one holdout over-projected them by 5 FP/game on 32 games: over two seasons
  (about 600 such games) they were under-projected by 0.7 instead, and no version of the reset helped beyond noise
  without making that bias worse.
- **Results.** Validation (30 weeks, about 25,500 games, next day): per-game error 9.84 vs 10.05 for the season
  average and 9.92 for the first version, weekly-total error 24.5% vs 26.9%, ranking of the relevant pool 80.4%
  vs 78.2%, bias -0.05 vs +0.84 FP/game, 80% coverage 78.5% vs 70.9%. Week-ahead horizon: 9.94 vs 10.13, weekly
  26.9% vs 28.3%, bias +0.31 vs +0.91. On the locked holdout (two recent weeks, about 1,500 games) the engine
  ranked players better for next-day decisions (+1.2 points, interval excludes 0) and its range held (82%
  coverage), but per-game error was no better than the season average (+0.03, interval spans 0) and it
  over-projected by 0.6 FP/game: the gains are modest and need watching as weeks accumulate. On the next holdout
  (one of those weeks plus a new one, about 1,850 games) next-day per-game error did beat the season average (9.36
  vs 9.46, interval excludes 0), as did weekly error and ranking; coverage 81%. Bias was again -0.6 FP/game, mostly
  from the shared week (-1.1 vs -0.3 in the new one). Week ahead, only the ranking gain was beyond noise. The latest
  holdout (about 2,280 games) beat the season average for the next day (9.43 vs 9.57) and, for the first time, for days
  ahead (9.52 vs 9.64), both beyond noise, with bias -0.35 and -0.02; starters are still over-projected by 1.2 FP/game.
- **Harness addition**: warm-up weeks (walked, not scored), so a short run such as the holdout starts with the
  learned range it would have live.

## Engine rebuild: lineup optimizer

`engine/availability.py` adds the second half of the outlook, P(plays), and `engine/lineup.py` turns the outlook
into a daily lineup. Expected FP for a slot = P(plays) x projected FP if he plays.

- **P(plays), without a tag** (every day before the recorder, and future days past a tag's reach): a table
  measured on three past seasons' box scores, P(plays the next team game | straight team games missed, FP/G tier).
  It barely moves from season to season: about 0.91 for a 15+ FP/G player who played the last game, 0.52 after
  one miss, 0.30 after two, 0.18 after 3-5, 0.09 after 6-10, 0.03 after 11+ (fringe players lower at streak 0:
  0.75, coaches' decisions).
- **P(plays), with a tag** (recorded before each day's first tip): OUT = 0 until ESPN's expected return date
  (default a week), then back at streak 0 with the projection's return ramp; day-to-day 0.6 and doubtful 0.2 on
  the tag's own day only. These two priors are flagged unverified until recorded days can measure them. ACTIVE
  is not a flat 0.97: it reads the measured table (deep-bench players sit often even when healthy), and a player
  just cleared from an injury tag counts as streak 0. On the first recorded day this rule scored a Brier of 0.125
  against 0.154 for the table alone and 0.217 for the flat priors (one day: a direction, not a measurement).
- **Optimizer**: max-weight assignment of players to the league's starting slots (read from ESPN), daily locks
  respected, a player with a game always beats an empty slot. Close calls go to the steadier floor: utility =
  expected FP + 0.1 x P(plays) x his own 10th-percentile game (shifted to the projection). The projection's learned
  range is pooled across players, so it can't tell a steady player from a streaky one; his own spread can. The
  floor term cost nothing in replay. Players with no game yet this season fall back to last season's FP/G.
- **Replay** (`engine/replay.py`, `scripts/replay.py`): every team-day of the season re-decided from what was known
  before the day's first tip, scored on the actual box scores, against each manager's actual lineup (replayed
  totals match ESPN's daily team points on 100% of team-days) and the hindsight best. Measures: FP per team-day vs
  actual and vs hindsight (90% intervals, team-weeks resampled), share of the hindsight gap closed, and "start the
  right player" % on contested days (more players with a game than slots).
- **Results** (all teams, about 390 validation team-days): the engine scored +1.9 FP per team-day over the actual
  lineups (interval +0.1 to +3.5) and closed 29% of the gap to hindsight; holdout (120 team-days) +2.2, same
  direction, interval spans 0. The whole gain came from days that weren't contested (filling slots left empty);
  on contested days managers did better, because they could react to news up to each tip. A diagnostic policy that
  knows who played (perfect availability news) gains another +1.9 FP per team-day (interval +1.2 to +2.6) and
  then wins contested days too: the projection ranks well, and the missing piece is availability news. That is
  what the recorded pre-lock tags and a re-check before later tips are for. P(plays), the floor term and the
  projection (vs the season average) were each within noise of the alternatives on this sample (62 contested
  team-days). The next holdout (120 team-days, 29 contested) gave +3.6 FP per team-day, interval -0.6 to +7.5: the
  same direction a third time, still not beyond noise on two weeks alone. The latest one (130 team-days, 37 contested) gave
  +5.1 (+0.8 to +9.4), the first beyond noise, and with recorded tags in it P(plays) now earns its place: without it the
  lineups lose 3.3 FP per team-day (1.1 to 5.3).

## Engine rebuild: add/drop and IR

`engine/moves.py` values roster moves on the same per-game outlook as the lineup, and `engine/move_replay.py`
replays them on past weeks.

- **Week**: the lineup-aware gain over the rest of the matchup. Each remaining day the best lineup is solved with
  and without the move, so an add on a day when every slot already holds a better player counts for nothing. A
  waiver claim counts from the day it clears, and the player it drops keeps playing until then.
- **Rest of season**: value over replacement. A player's per-game value = long-run P(plays) x projected FP;
  replacement = the best free agent sharing a base position (an immediate add with enough games). ROS value = his
  remaining team games x his margin over that level (from the return date when he is OUT).
  score = week gain + ROS weight x the add's ROS value - 1.0 x the drop's ROS value. The drop counts at full weight
  because a dropped player above replacement is claimed and gone; the add's future is uncertain. The ROS weight
  follows the standings: 0.15 within a week of the playoff cut line or below it, 0.40 two weeks or more clear, else
  0.25.
- **Rules**: an OUT player goes to IR before anyone is dropped when an IR slot is open; a player 3+ FP/G (actual,
  this season) above the best free agent at his positions, or with fewer than 3 games this season, is never
  proposed as a drop unless he is out for the season; a player on IR who is no longer OUT blocks every add under
  ESPN's IR lock, so he is flagged first (swap with an OUT player, else activate and drop the cheapest). A free
  agent with an absence streak keeps that streak's P(plays) in his ROS value (an unknown injury is the add's risk).
  Every proposal shows each player's actual season form next to the projection and flags a gap over 20%.
- **Hot streaks**: tested on the season's adds across the league. Managers do add players after hot streaks and
  those players do regress, but the projection already keeps only about a sixth of a short streak, close to what
  held up afterwards; the bias on the hottest adds was within noise. No discount.
- **Replay**: each team-week replayed from Monday's roster on three paths: hold (no moves), the manager's actual
  rosters, and the engine making its own best move each day before the first tip (one add a day at most). IR slot
  changes follow the manager on every path, so only adds and drops differ. Every path is scored with the
  hindsight-best lineup on the actual box scores: week gain over hold, plus the end-of-week roster held for the
  next 14 days (never past the evaluation split). 90% intervals, team-weeks resampled.
- **Roster cap in the replay.** Every path copies the manager's IR changes, and a path left over the active cap by an
  activation then makes the drop the league would force: the lowest rest-of-season value among its unprotected
  players, never the player just activated. The first version of the replay skipped that drop, and it also counted
  team-weeks with a trade that were meant to be left out. Both are fixed, and the results below are the corrected
  ones; the earlier "+45 FP over the managers' moves" was mostly these two errors.
- **Results** (60 validation team-weeks without a trade, all teams): the engine's moves gained about +94 FP per
  team-week over holding the roster (interval +56 to +139), against +79 for the managers' actual moves (+51 to +110).
  The difference, +15, is within noise (-26 to +61), with 2.8 adds per team-week vs 2.0. On the teams that manage
  actively it is -26 (-62 to +4), and a careful manager's few news-driven adds beat the engine clearly. So the engine
  beats doing nothing and is not shown to beat the managers. A move must score above 20: with no bar the replay gains
  the same but makes half again as many adds (4.3 a week). Replacement at the 3rd or 5th best free agent, symmetric
  drop weight, a fixed ROS weight, a minimum per-game edge, a direct add-vs-drop ROS comparison, capping a free
  agent's ROS at his actual form and leaving teammates' absences out of ROS were all within noise or worse.
- **Holdout** (20 team-weeks, ROS window cut to 7 days or less): the engine's moves gained +93 FP per team-week over
  holding (interval +60 to +130). That run predates the roster-cap fix; both of its paths
  carried the same extra players, so it still says the moves beat holding, but its comparison with the managers' moves
  is void. The next one, on the corrected replay (14 team-weeks without a trade): +82 over holding (+44 to +120) and +16
  over the managers (-14 to +53), the same margin as on validation and still within noise.
- **Forced drops live.** When a healthy player on IR needs a spot on a full roster, the engine proposes the activation
  together with the drop that costs least. Two players in that position get two different drops, and when every
  candidate is protected it still names one and says a 2-for-1 trade first would be better. An injured free agent
  no longer sets the replacement level.

## Engine rebuild: trades

`engine/trades.py` values and suggests trades on the same outlook, and `engine/trade_replay.py` replays its
suggestions on past weeks. It never sends an offer.

- **Both sides, same code.** Each player's value over replacement (VOR) = his per-game value (long-run P(plays) x
  projected FP) over the best compatible healthy free agent x the games he has left through the fantasy final. Each
  team's gain = its best-lineup expected FP on every remaining day with the trade minus without it.
- **Roster rules count.** A side over the cap cuts the player its lineup misses least; an open spot is filled from the
  free agents; an injured player takes an open IR slot. With and without the trade, each side may also swap one player
  for a free agent, so a hole the wire fills for free is not a gain. A cut the roster needs anyway (a healthy player on
  IR) is not blamed on the trade. The trade's gain is sensitive to these assumptions: an early version assumed a poor
  cut without the trade, and most of its suggested gains disappeared once both sides made their best cut.
- **Fairness is a hard rule.** The two packages must be within 15% of the bigger one (or 60 FP), on the projection and
  again on actual season form, and a forced cut may not push either side past that. Lopsided trades are refused in
  either direction.
- **Never on projection alone.** A suggestion must gain our lineup 40 FP through the final, and cost the other lineup no
  more than 20, on the projection and on actual form.
- **Acceptance check.** The other manager sees ESPN's season averages and names, not this outlook. Each player's
  visible value is his season average, leaning on ESPN's preseason projection while he has few games. The offer index
  compares the players one for one, best first; extra players count only for what they add over the visible free
  agents; asking for a team's best player without giving back a better-looking one costs 0.15. Offers below -0.10
  are never suggested. These sizes are judgement calls: refused offers leave no record to fit them to.
- **Output.** Every proposal carries the move, why, the gain this matchup and after it, what is given up, the other
  side's result, forced cuts, the visible values, recent news, and a closing time: the decision window or the league's
  trade deadline (read from ESPN), whichever comes first. After the deadline it proposes nothing.
- **Replay** (60 validation team-weeks, up to 5 suggestions each, both rosters followed for at most 28 days on actual
  box scores, in FP per 7 days, 90% intervals with team-weeks resampled): 193 suggestions gained our side +3.9 (-4.5 to
  +12.9) against +7.4 predicted, and moved the other side by -9.0 (-18.0 to +0.4) against +0.3 predicted. Random fair
  trades did worse than the engine's by 7.1 per team-week (0.0 to 14.2). So the direction is right and the size is small,
  and a gain from trading is not proven beyond noise. The rule that a suggestion hold on both measures did no better
  or worse than using one of them; it stays because it is the safer rule. The values trades rest on do hold up: over the
  same windows the projection's totals were closer than the season average's (7.29 vs 7.75 FP per team game, interval
  of the difference excludes 0) and ordered 75% of player pairs correctly vs 73%.
- **Limits.** Nobody refuses a trade in a replay, consecutive weeks' windows overlap, and the league's own trades are too few
  to learn from (six in those weeks; the four the stored lineups could judge all broke the fairness rule).
- **Holdout** (20 team-weeks, trades followed 6 or 13 days): 52 suggestions gained our side +0.6 per 7 days (-21 to +23)
  against +12 predicted, not separable from random fair trades. The values hold up again (9.52 vs 9.93 FP per team game,
  69% of pairs vs 67%). So the trade engine is a fairness check and a source of ideas; it has not shown that trading on its
  suggestions gains points.

## Engine rebuild: injury tags from news

ESPN serves only the current injury tag, so the recorder's snapshots start in December and miss the days the machine
slept. Its player news is timestamped and its status headlines follow a fixed wording ("X (ankle) has been ruled out for
Friday's game"), so `engine/news_tags.py` rebuilds the tag as it stood at any moment since opening night.

- **How good the tags are** (rostered players, 45 minutes before the day's first tip, seven validation weeks): out 1 of 175
  played, doubtful 0 of 6, questionable 59 of 111, probable 21 of 22, available 104 of 105. The Brier score of P(plays)
  halves, from 0.075 with the absence-streak table to 0.036.
- **Timelines**: "will miss four to six weeks" counts as out to the far end (6 of 330 such games were played). After a game he
  is ruled out of with nothing else said, the streak table is read one game further on.
- **Use**: P(plays) for the day, and which teammates sit tonight or are back. `Policy(news=True)` in the lineup replay,
  `MovePolicy(news=True)` in the move replay. Live, the engine's posts and alerts read it.
- **Lineups**: +0.83 FP per team-day over the engine without news (interval +0.34 to +1.37), half of what knowing exactly
  who plays would give. Deciding again before every later tip added nothing measurable.
- **Add/drop**: +66 FP per team-week over the same engine without news (+30 to +100; +35 [+7, +64] without its best week).
  Most of it is the out status and the IR moves it allows (+56 with that alone), which the live engine already gets from
  ESPN: the earlier replays were blind to injuries and undersold it. Against the managers' own moves the engine goes from
  +15 (-27 to +62) to +81 (+31 to +137), and on teams that make moves from -28 to +26 (-5 to +63).
- **Holdout**, by rules written before opening it (adopt if both point estimates are positive): lineups +2.2 FP per team-day
  (+0.9 to +3.6), add/drop +17 FP per team-week (-12 to +49, most of it one team-week). Adopted.
- Two replay flaws were fixed on the way: a player the engine put on IR was brought back by the manager's own slot the next
  day, and mirrored IR moves could exceed the IR slots.

## Engine rebuild: the official injury report and how long absences run

Built and measured on days before Dec 28; whether it stays is decided on two later weeks, by rules written before reading
them. Until then each has its own switch: the curve for every plan, the report for lineups and alerts only.

- **Source** (`engine/official.py`): the NBA publishes every team's injury list as a PDF, every 15 minutes, with a status per
  game (out, doubtful, questionable, probable, available) and the reason. The recorder fetches the reports that matter for the
  day's decisions, one at a time with a pause; `scripts/backfill.py --official` fills past days (298 of this season's 298 were
  there). Players are matched by normalized name and team; the 11 it couldn't match aren't in ESPN's player pool. A report
  counts from one minute after its stamp. The files stay in the local cache, for private use. ESPN's own tag still decides IR eligibility.
- **Merging with the news** (`engine/injuries.py`): a final ruling beats an open tag whichever came first (70 of 71 such
  rulings were right); of two rulings the later one counts, of two open tags the report's.
- **Measured rates** (`engine/injury_fit.py`, `scripts/fit_availability.py`), 45 minutes before the day's first tip, 90%
  intervals with players resampled. Values under 60 games keep the older rate, and a split by tier has to improve later weeks.

  | Status | 15+ FP/G | under 15 FP/G | before |
  | --- | --- | --- | --- |
  | Out | 0.1% (944) | 0.4% (734) | 0, kept |
  | Doubtful | 1 of 20 | 0 of 15 | 5%, kept: too few |
  | Questionable | 63% [58, 68] (266) | 37% [29, 45] (106) | 55% |
  | Probable | 91% for both (88) | | 95% |
  | Available | 97% [95, 98] (315) | 63% [53, 73] (87) | 98% |
  | Not on his team's list, played the last game | 99% (5,261) | 80% (2,785) | streak table |
  | Not listed, missed the last game | 62% [53, 75] (92) | 50% after 1-2 games (794), 33% after 3+ (467) | streak table |

- **Absences**: ESPN's return date is the earliest one, often just the next game. Players averaging 15+ FP played 40% of
  their games on or after it, where the old rule said 92%. `StreakTable.fit(curve=True)` measures, on three past seasons' box
  scores, P(plays the j-th team game from now | games missed so far, tier). OUT stays 0 before the date; from it on, the
  curve continues from the games missed by then, for the lineup days ahead and for rest-of-season games alike.
- **What it is worth so far**: tonight's P(plays), report and news against news alone, on the last two development weeks: Brier
  -0.025 [-0.030, -0.021] (the rates were partly fitted on those days). Days ahead for players listed out: -0.134 [-0.175,
  -0.093]. Known flaw: under 15 FP/G the curve is too optimistic in the first games of an absence.
- **Decisions, on validation**: lineups +0.30 FP per team-day over news alone (-0.01 to +0.68), +0.41 (+0.09 to +0.80) when both
  decide again before every tip. Add/drop with the report is lower, -12 FP per team-week, and within noise (-29 to +5); the curve
  alone changes little (-0.2, -7 to +7). The report moves the value of few free agents, so most of that gap is which of
  several near-equal players gets picked first.
- **Scored the same way later**: `scripts/score_injuries.py` compares old and new inputs through the code the engine runs, and
  refuses the reserved weeks (`engine/backtest.RESERVED_WEEKS`) until both are final.

## Engine rebuild: minutes model

`engine/minutes.py` (model `engine_min`) keeps the engine's FP per minute and replaces its minutes, star-teammate bump and
return ramp with one linear model: his own minutes (season, last 10, last 3, last game), starts, games missed, and the
minutes freed by absent rotation players, counted about twice for his own or the next position, less what his last three
games already had of it. One set of weights for tonight, when the absences are known, and one for days ahead, when only the
running ones are. Weights are least squares on past seasons (`scripts/fit_minutes.py`) and hardly move between them.

- On seasons it wasn't fitted on, next day, against the engine: MAE -0.127 [-0.156, -0.103] on last season and -0.115
  [-0.166, -0.074] on this one, weekly error -0.9 points, ranking +0.6 to +0.9 points. With only the absences known 45
  minutes before tip the gain holds (-0.094 [-0.137, -0.057], measured on the prototype).
- Week ahead: per-game error is the same, weekly error (-0.3) and ranking (+0.2 to +0.5) are better.
- It has not improved decisions: lineups -0.2 FP per team-day and moves -8 FP per team-week against the same policy on the
  engine's projection, both within noise.
- **Holdout**: next-day MAE -0.04 (-0.10 to +0.04), but bias -0.55 against the engine's -0.35, past the limit set beforehand
  (0.15 further from zero). Not adopted: the engine's own minutes stay.

## Engine rebuild: posts and alerts

With `engine_posts` on, the morning report, the post-final run, the re-checks, the re-run after a move and the alerts all
come from the engine, so no two disagree. Off, the older agents run exactly as before.

- **One run** (`engine/report.py`): injury data first, then lineup, add/drops and IR moves, then the extras (the plan for
  players still out on IR, trades, matchup projection, news digest, league section). An extra that fails is named in the
  post. If the lineup or the moves fail, the older agents' post goes out and its first line says so.
- **The same start for everything** (`engine/desk.py`): the windows, the right day's rosters, the injury data and the fitted
  models are worked out in one place. The full run and the command-line tools (`scout`, `lineup`, `trade`, `player_check`)
  both begin there, so a script and a post show the same moves with the same ids. The tools use the engine whatever the
  switches say about posts; `--old` runs the older agents.
- **Injury data before the run** (`engine/live.py`): ESPN's news for the user's roster, the opponent's and the top free
  agents, and with `official_report` on, the newest official report. Lineups and alerts read both; add/drops, IR moves and
  trades read the news only. A move naming a player the report has out or doubtful says so, at an unchanged value. A
  source that can't be read is named, and the run goes on without it.
- **The right day's roster**: from a night's first tip until ESPN's overnight rollover, a move the user makes shows only in
  the next day's roster. The engine reads that one for add/drops, IR moves and trades (and for the lineup once every game has
  tipped), so a late-night post doesn't propose a move already made. The older agents read the current day's.
- **Early runs**: the report's rates were measured 45 minutes before a tip. More than 75 minutes before the first one, or
  with an old report, statuses are marked early, and "not on his team's list" isn't read as healthy.
- **The post** (`engine/posts.py`) reads in order of urgency inside Discord's 2,000 characters: IR lock, what to do before
  the next tip, the rest. Each move says what, why, points this week and rest of season, what it gives up, the deadline and
  its id. Too long, it is shortened from the end up. Trade ideas stay in the report as a fairness check, since the replays
  showed no gain from them.
- **Players still out on IR** get one line each: the move to make once ESPN clears them, valued as if just cleared.
- **Nothing new, no post**: re-checks are compared by the moves themselves, without their deadlines and without which idle
  player makes room in a lineup. A quiet re-check keeps the posted ids in the day's proposal file, so they can still be decided.
- **Starter alerts** (`engine/starters.py`): while a player of the user's has a tip ahead, each 5-minute poll reads his news
  and, at most once per 15 minutes, the newest official report. A starter whose status got worse, to questionable or below,
  sets off one message: who to start instead, his expected points and lock time. Once per change; what a full post already
  said isn't repeated. ESPN's own tag counts when it gets worse between two polls, not when it was there before: ESPN leaves
  the tag of a player's last game standing (Dec 18 - 27, all five players tagged out on ESPN but questionable in the news
  played). A fresh "out" beats a report that still says questionable; "day-to-day" counts only when nothing is reported.
- **A lineup is posted once**: the next re-check doesn't repeat the lineup of a starter alert, and a lineup the user has set
  on ESPN isn't news either. One that no longer holds is.
- **Matchup score and top-N race** (`engine/week.py`, with `engine_sections` on): each team's points so far plus its best
  lineup on every day left, on the outlook the lineup and the moves use, so the day of the proposed lineup counts exactly
  that lineup. Starters whose game is on count for the part still to be played, and later days use the next day's rosters.
  Compared with the totals 18 saved reports had for three finished weeks, the average miss per team fell from 71 to 62
  points and the bias from +19 to -5.
- **News digest** (`engine/digest.py`, same switch): ESPN, RotoWire and NBC from the store, one line per story. It reads the
  sentence about the player himself, so a box-score recap that mentions a hurt teammate isn't an injury report. Of several
  statuses for one game the latest counts, and a status for a game that is over is routine. Alerts and posts know what the
  other has said. The state files keep the older digest's format, so the older one can take over in an alert when this fails.
- **League section** (same switch): the older watcher's rules on the engine's values. A player who is out keeps his value,
  so dropping him to a friend no longer goes unnoticed.
- **After the first tip** no add, drop or IR move stands under "before the next tip": they are listed for the next game day.
  A late re-check speaks up only when the lineup changed, or when the lineup it posted earlier no longer holds.
- **Alerts** (`engine/alerts.py`): a player another team drops is valued by the same move search as the full run, and a
  completed trade by both rosters before and after it. While rosters are locked the alert says from which day an add counts. The engine isn't started when the scheduled task has under three
  minutes left.

## Design choices

- **Proposals are the only output that asks for action.** Each one has a stable id: a short SHA-256 of
  the move's canonical JSON, including the target day. The same move proposed by the scout and by an
  alert gets the same id, and an approval from an earlier day can't match a later move.
- **One valuation path.** The scout, IR options, trade analyst, league watcher and alerts all value
  players through the same asset object, projection and replacement level, so a model change reaches
  all of them at once.
- **Seed, then diff.** Every state file (seen transactions, news, player teams, injury status) starts with
  a quiet first run and afterwards reports only changes, so a restart never replays old events.
- **Failures stay contained.** News or adjustments failing never sinks the morning report; a failing engine
  run falls back to the older agents and says so; ESPN errors back off exponentially, with one Discord
  warning per outage.
- **Secrets and private data stay out of the repository.** ESPN cookies and the webhook URL live only in
  `.env` and are never printed. `scripts/leak_scan.py` checks tracked files, staged changes and the full
  history for those secrets and for the league's team and manager names, read live from ESPN.
- **Verification against live data.** Changes are checked with unit tests on synthetic rosters, game
  logs and feeds, and with read-only runs against a real league. Refactors are compared against a
  recorded baseline run.

## What's next

- **Engine rebuild, next steps**: judge the official report and the absence curve on the two reserved weeks by the rules
  written beforehand, and set their switches to match. Then retire the agents.
