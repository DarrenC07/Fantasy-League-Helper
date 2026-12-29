# Fantasy League Helper: project conventions

Decision support for ESPN fantasy basketball points leagues. See README.md and docs/DESIGN.md.
League-specific notes, if any, live in CLAUDE.local.md and docs/private/ (both gitignored).

## Rules
- Read-only toward ESPN. No code writes to ESPN (no lineup changes, adds, drops, trades or IR
  moves). The system proposes, alerts and records decisions; the user makes every move in the ESPN app.
- League rules come from ESPN at run time (`core/league_settings.py`): scoring, lineup slots, roster
  cap, trade deadline, playoff teams, acquisition limits, matchup calendar. Never hardcode them.
  Options ESPN doesn't expose go in league.toml (see league.example.toml).
- Secrets (ESPN cookies, Discord webhook) live only in .env. Never print, log or commit them.
- No league, team or manager names in tracked files: use placeholders ("Team A") in code, tests and
  docs. Real NBA player names are fine.
- Every agent starts from `core/timing.py: decision_window()`: trust stats only through
  `stats_final_through`, aim at `target_period`, and state `closes_at` in every proposal. Adds, drops, IR moves and
  trades use `roster_window()` on top of it: they lock at the day's first tip, a lineup slot at the player's own tip.

## Before every push
- Tests: `.venv/Scripts/python.exe -m pytest -q` (the venv has espn-api; the system Python may not).
- Leak scan: `python scripts/leak_scan.py --history` must report clean (secrets and private names).
- Agents return data (`Proposal`s, report objects); scripts only format them. Keep it that way.
