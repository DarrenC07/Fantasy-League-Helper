"""The rebuilt valuation and decision engine (docs/DESIGN.md).

Phase A: the data foundation. `engine.store` (SQLite in cache/engine.db), `engine.espn_parse` (pure parsers of ESPN's
raw JSON), `engine.backfill` (everything ESPN still serves), `engine.recorder` (daily snapshots of what can't be
recovered later: injury tags, return dates, ESPN projections, % rostered, news, player props, pre-game lines).
Phase B: the backtest harness. `engine.history` (point-in-time views of the store), `engine.backtest` (walk-forward
runs, metrics with bootstrap intervals, the locked holdout), `engine.scoreboard` (the results page).
Read-only toward ESPN.
"""
