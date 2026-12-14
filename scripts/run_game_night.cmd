@echo off
rem Game-night due check for Windows Task Scheduler (task "FantasyManager Game-Night Runs"), every 5 min.
rem scripts\game_night.py runs the post-final run or a pre-lock re-check only when one is due; otherwise it exits quietly.
rem Read-only toward ESPN. Output is appended to cache\game_night.log (gitignored).
cd /d "%~dp0.."
if not exist cache mkdir cache
".venv\Scripts\python.exe" scripts\game_night.py >> cache\game_night.log 2>&1
