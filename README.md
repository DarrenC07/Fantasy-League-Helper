# Fantasy League Helper

A multi-agent decision-support system for ESPN head-to-head points fantasy basketball leagues. It reads each league's rules (scoring, lineup slots, roster limits, trade deadline, playoffs, acquisition limits) from ESPN, so it works for any ESPN points league. Every night before lineups lock, it proposes lineup, add/drop, injured-reserve (IR), and trade moves. Each proposal comes with its reasoning, its projected point impact this week and for the rest of the season, and what it gives up.

It only reads from ESPN and never writes to it. The system proposes, alerts, and records decisions, and I make every move myself in the ESPN app.

<!-- Screenshot to add: a morning report or a Discord alert, with other managers' names blurred, saved as docs/screenshot-report.png. -->

## Features

- **Lineup optimizer:** picks each day's starters for the league's slots from position-eligible players as an assignment problem, solved with the Hungarian algorithm (SciPy `linear_sum_assignment`). Players whose game has started keep their slot.
- **Waiver and streaming scout:** values each add/drop by how much it changes the best possible lineup over the rest of the matchup, and by value over a replacement-level free agent at the same position. It respects the per-matchup acquisition limit, and every proposal is checked against the player's game log and recent news.
- **IR options:** when an injured player is healthy again or close to returning, it lists the choices (activate and drop someone, swap in another injured player, or keep him on IR), each with its own impact. It also flags a healthy player left on IR, which blocks all adds when the league's IR lock is on.
- **Trade analyst:** simulates the rest of the season day by day, with and without a trade, under the league's active roster cap. It checks fairness in both directions using value over replacement, and suggests fair trades.
- **League watcher:** tracks standings and, when the league has a weekly top-N bonus, the race for it. It flags suspicious trades between other teams: lopsided value, repeat trading partners, deadline timing, quick flips, and trades between teams in a close matchup.
- **Real-time alerts:** polls the league activity feed every 5 minutes and posts each new add, drop, and trade to Discord. When another team drops someone worth more than our weakest player, the alert is marked ACT NOW (free agent) or CLAIM EARLY (on waivers) and comes with a ready-made proposal.
- **News pipeline:** merges and de-duplicates player news from ESPN, RotoWire, and NBC Sports, flags urgent items (injuries, role changes, trades), and detects team changes and injury-status changes, such as a pushed-back return date, even when there is no news item.
- **Projection adjustments:** scales rest-of-season value by each player's likely availability, plus temporary role multipliers and back-to-back rest patterns, all validated against game logs.
- **Rebuilt engine:** a second valuation engine, backtested on past seasons and replayed against real decisions, behind switches in `league.toml`. With them on, every report, re-check and alert comes from it. It reads player news and the NBA's official injury report first, and alerts within minutes when a starter is ruled out, with who to start instead. If it fails, the original agents' post goes out.
- **Decision log:** `scripts/decide.py` records each approve/reject, with trades needing an extra confirmation flag.
- **Action tracking:** every alert poll and daily run compares my own ESPN moves (found by team id in the activity feed) and that day's roster slots with the open proposals. Each proposal is logged as taken (with ESPN's timestamp) or not taken once its deadline passes. After a match, proposals that conflict with it (same drop, same IR player, same lineup day) are cancelled and the agents run again.

## How it works

```
daily run (8 AM ET):
  refresh web news → compute the decision window → apply projection adjustments
  → optimize the lineup → scout waivers → list IR options → project the week for every team
  → build the news digest → watch the league → value and suggest trades
  → write the report → post the summary and the full report to Discord

alerts (every 5 minutes, 7 AM to 1 AM ET):
  read the activity feed → diff against saved state → post new adds, drops and trades,
  urgent news, and injury-status changes to Discord
  → match my own moves to the open proposals → after a match, cancel conflicts and re-run
```

### Valuation

- **League settings:** scoring, slots, roster cap, IR slots, trade deadline and review rules, playoff teams, acquisition limits and the matchup calendar are read from ESPN once per run (`core/league_settings.py`). Your team is found from your ESPN login.
- **Scoring:** fantasy points come from the league's scoring table applied to each box score. Players are judged on game-by-game FP and consistency (floor, bust rate, coefficient of variation), not on points per game.
- **Projection:** blends season form with last-15-game form (60/40), and uses ESPN's preseason projection as a prior that fades as games are played: `w = 5 / (5 + games played)`.
- **Marginal value:** a move is worth the change in the best possible lineup's FP over the remaining days, after slot limits, not a player's raw total.
- **Replacement level:** the best available free agent at the same position. Rest-of-season value is measured above that level.
- **Availability:** the share of remaining games a player is likely to play, blending this season's rate with last season's as a prior, with a floor. It discounts only a player's margin over replacement, since a bench player fills the slot on nights he sits.

### Timing

NBA stats aren't final until the last game of the night ends. Two locks close a day, and both settings are read from ESPN: a player can be started or benched until his own tip-off, while adds, drops, injured-reserve moves and trades can lock for the whole league at the day's first tip-off. Every agent starts from one function, `decision_window()`, which gives the last day with final stats, the day being decided, and the deadline. `roster_window()` gives the same for roster moves: once the first game has tipped, they are planned for the next game day. Every proposal states its deadline.

### Design choices

- **Agents return data, and the scripts only format it**, so the daily report, the command-line tools, and the alerts share one code path.
- **Every agent values players through one shared function**, so a model change reaches all of them at once.
- **State files start with a quiet first run and then report only changes**, so a restart never floods Discord with old events.
- **A proposal's id is a hash of the move itself**, so the same move gets the same id whichever agent proposes it. Ids include the target day, so an old approval can't match a later move.
- **Secrets stay out of output and history:** ESPN cookies and the Discord webhook live only in `.env`, are never printed, and a scanner checks every commit for them.

## Results

- Runs unattended on a schedule: morning reports, a run once the night's stats are final, re-checks
  before each wave of tip-offs, and real-time alerts on Discord. It proposes; it never makes a move.
- Caught a trade that ESPN's news feed missed, by comparing each player's team against a saved snapshot and the RotoWire and NBC feeds.
- Flagged a one-day player loan between two teams that were playing each other in a matchup projected within 1%.
- Found rest patterns on the second night of back-to-backs that cut two players' rest-of-season value by 37–39%.
- A live check caught a modeling flaw before it reached a recommendation: the first availability model proposed dropping a 34.7 FP/G starter and inflated trade gains about 7x. The fix, discounting only the margin over replacement, is now covered by tests.

## Tech stack

| Area | Tools |
| --- | --- |
| Language | Python 3.12 |
| Data | `espn-api` plus raw ESPN endpoints; RotoWire and NBC Sports news pages and feeds |
| Modeling | SciPy (Hungarian algorithm), custom projection, availability, and valuation models |
| Delivery | Discord webhooks, Windows Task Scheduler |
| Testing | pytest |

## Project structure

```
core/      league settings, scoring, ESPN client, projection, consistency, timing, schedule,
           proposals, notifications
agents/    lineup optimizer, waiver scout, IR options, trade analyst, league watcher,
           live alerts, news (ESPN + web), projection adjustments, action tracker, orchestrator
engine/    the rebuilt engine: SQLite store, ESPN backfill, daily recorder, backtest harness, per-game
           projection, P(plays), lineup optimizer, add/drop and IR moves, replays of past decisions,
           posts and alerts (behind switches)
scripts/   command-line entry points, Task Scheduler wrappers, and scheduler.py (host runner)
deploy/    Dockerfile, docker-compose.yml and a systemd unit for running it on a server
tests/     unit tests on synthetic rosters, game logs, feeds and news
docs/      DESIGN.md: architecture, valuation approach and design choices
```

## Getting started

Requires Python 3.12 and a points league you belong to on ESPN.

```bash
git clone https://github.com/DarrenC07/Fantasy-League-Helper.git
cd Fantasy-League-Helper
python -m venv .venv
.venv/Scripts/activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then fill in the values below
cp league.example.toml league.toml   # optional: league options ESPN doesn't expose
python scripts/daily.py
```

`.env` settings:

| Key | Meaning |
| --- | --- |
| `ESPN_LEAGUE_ID` | Your league's id (from the league URL) |
| `ESPN_YEAR` | Season year, e.g. `2027` for 2026–27 |
| `ESPN_S2`, `ESPN_SWID` | ESPN login cookies, needed for private leagues |
| `ESPN_TEAM_ID` | Optional. Your team is found from your ESPN login (SWID); set this only to pick another team you co-manage |
| `DISCORD_WEBHOOK_URL` | Optional. Without it, Discord posts are skipped |

The cookies and webhook URL are kept only in `.env`, which is gitignored.

`league.toml` (optional, gitignored) holds what ESPN's API doesn't expose:

| Key | Meaning |
| --- | --- |
| `weekly_top_n_bonus` | Extra league point for finishing in the top N of the week's points. `0` (default) = off |
| `timezone` | Time zone for report times and the alerts' polling hours. Default `US/Eastern` |
| `engine_posts` | Reports, re-checks and alerts from the rebuilt engine. Default `false`: the original agents |
| `official_report` | The engine's lineups and starter alerts also read the NBA's official injury report. Default `false` |
| `absence_curve` | The engine's measured curve for how long absences last, in every plan. Default `false` |
| `engine_sections` | Matchup score, top-N race, news digest and league section from the engine too. Default `false` |

## Usage

```bash
python scripts/daily.py                                  # full daily report → reports/YYYY-MM-DD.md
python scripts/alerts.py --once                          # one alert poll (loops without --once)
python scripts/game_night.py --plan                      # today's post-final run and pre-lock re-checks
python scripts/game_night.py --run pre_lock --dry-run    # one run of that type, nothing posted or logged
python scripts/lineup.py                                 # lineup and matchup projection
python scripts/scout.py                                  # add/drops and IR moves
python scripts/trade.py --give "Player A" --get "Player B"   # evaluate a trade (no args: suggestions)
python scripts/player_check.py "Player Name"             # game-log consistency, outlook, news
python scripts/scout.py --old                            # the original agent's version (these four scripts)
python scripts/decide.py <id> approve|reject [note]      # record a decision on a proposal
python scripts/track.py --dry-run                        # which open proposals match my ESPN moves
python scripts/backfill.py                               # fill cache/engine.db with everything ESPN still serves
python scripts/backfill.py --official                    # this season's official NBA injury reports (local, private use)
python scripts/fit_availability.py                       # how often each injury status plays, how long absences run
python scripts/score_injuries.py                         # chance-to-play forecasts, old inputs vs new
python scripts/record.py --plan                          # the recorder's snapshots (the game-night check takes them)
python scripts/backtest.py                               # walk-forward backtest of the engine's models + scoreboard page
python scripts/replay.py --live                          # past days re-decided by the engine vs actual lineups + hindsight
python scripts/move_replay.py --live                     # past weeks' add/drops re-decided by the engine vs actual moves
python scripts/trade_replay.py                           # past weeks' engine trades, scored for both teams
```

Scheduling on Windows: `scripts/run_daily.cmd` is set up as a daily 8 AM task, `scripts/install_alerts_task.ps1` creates the 5-minute alerts task, and `scripts/install_game_night_task.ps1` creates the 5-minute due check for the post-final run and the pre-lock re-checks. `scripts/install_wake_task.ps1` (optional) wakes a sleeping PC once a night for the post-final run.

Scheduling on a server: `python scripts/scheduler.py` runs all three jobs in one process (`--plan` shows when each is next due). With Docker, put `.env` and `league.toml` in the repo folder and run `docker compose -f deploy/docker-compose.yml up -d --build`; `cache/` and `reports/` are mounted, so copy them over first to carry state. Set the host's time zone to the league's (the runner checks).

## Testing

```bash
python -m pytest -q                       # unit tests on synthetic rosters, game logs, feeds and news
python scripts/leak_scan.py --history     # checks tracked files and every commit for secrets and private league names
```

## How I built it

I built this with Claude Code as an AI pair programmer. I set the requirements and the league's rules, designed the valuation approach, and reviewed each step before it was pushed. Work followed a numbered roadmap, and each step ended with tests, a secret scan, a push, and a live check against real league data. [docs/DESIGN.md](docs/DESIGN.md) describes the architecture, the valuation approach and the design choices.

## Roadmap

- [x] Orchestrator, proposals, decision log, Discord notifications
- [x] IR options, league watcher, trade analyst
- [x] Real-time alerts and web news
- [x] News-driven projection adjustments (availability, role, rest)
- [x] League settings read from ESPN, so it works for any ESPN points league
- [x] Action tracking: match my actual ESPN moves to proposals (taken / not taken), cancel conflicts, recompute
- [x] More runs: one after the night's stats are final, and re-checks before each cluster of tip-off times
- [x] Hosting: one-process scheduler, Docker and systemd recipes; network retries; quieter re-checks
- [x] Engine rebuild, phase A: a local data store (four seasons of box scores, NBA results, every team's daily
      lineups, the league feed, news) and a recorder for what ESPN doesn't keep (injury tags, return dates, % rostered)
- [x] Engine rebuild, phase B: walk-forward backtest harness (no look-ahead, rolling origin, locked holdout,
      bootstrap intervals) and a scoreboard page; pre-game betting lines recorded
- [x] Engine rebuild, phase C: per-game projection (per-minute skill with last season's rate as the prior, minutes
      trend, star-teammate-out split, return ramp, a range learned from its own errors), kept factor by factor
- [x] Engine rebuild, phase D: P(plays) (injury tags + an absence-streak table measured on past seasons) and a
      daily lineup optimizer on the engine's outlook, replayed on every past team-day vs actual and hindsight lineups
- [x] Engine rebuild, phase E: add/drop and IR moves on the outlook (lineup-aware week gain, value over
      replacement, drops at full weight, IR before any drop, protected players), replayed week by week vs actual moves
- [x] Engine rebuild, phase F: trades on the outlook (both sides valued the same way, fairness on projection and actual
      form, an acceptance check on what the other manager sees), replayed on past weeks: the values beat season
      averages, a gain from trading is not shown
- [x] Engine rebuild, challengers: injury tags rebuilt from timestamped news headlines (adopted: better lineups and moves
      on the locked holdout), and projected minutes from who is out (not adopted: too much bias)
- [x] Engine rebuild, injury data: the NBA's official injury report as a source, P(plays) refit by status and player tier,
      absences measured past ESPN's return date; adoption to be decided on two reserved weeks
- [x] Engine rebuild, phase G part 1: reports, re-checks and alerts on the engine behind switches, injury data read
      before each run, an alert when a starter is ruled out, the original agents as the fallback
- [x] Engine rebuild, phase G part 1b: ESPN's two locks (roster moves at the day's first tip, lineup slots at each player's
      own), matchup score, news digest and league section on the engine (behind a switch), command-line tools moved over
- [ ] Engine rebuild, phase G part 2: injury report and absence curve judged on two reserved weeks, the original agents retired

## License

All rights reserved. The code is shared for viewing; please ask before reusing it.
