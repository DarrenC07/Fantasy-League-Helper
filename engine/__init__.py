"""The rebuilt valuation and decision engine (docs/DESIGN.md).

Phase A: the data foundation. `engine.store` (SQLite in cache/engine.db), `engine.espn_parse` (pure parsers of ESPN's
raw JSON), `engine.backfill` (everything ESPN still serves), `engine.recorder` (daily snapshots of what can't be
recovered later: injury tags, return dates, ESPN projections, % rostered, news, player props, pre-game lines).
Phase B: the backtest harness. `engine.history` (point-in-time views of the store), `engine.backtest` (walk-forward
runs, metrics with bootstrap intervals, the locked holdout), `engine.scoreboard` (the results page).
Phase C: `engine.projection` (FP if he plays, minutes, an 80% range).
Phase D: `engine.availability` (P(plays)), `engine.lineup` (daily lineup optimizer, live plan), `engine.replay`
(past days re-decided vs actual lineups and the hindsight best).
Phase E: `engine.moves` (add/drop and IR moves, live plan), `engine.move_replay` (past weeks re-decided vs the
managers' actual moves and the old scout's picks).
Phase F: `engine.trades` (both sides' value, fairness, acceptance, suggestions, live plan), `engine.trade_replay`
(past weeks' suggestions followed for both teams).
Challengers, judged on the phase F holdout: `engine.news_tags` (pre-game injury tags rebuilt from news headlines),
`engine.minutes` (projected minutes from who is out).
Read-only toward ESPN.
"""
