@echo off
rem League alerts poll for Windows Task Scheduler (task "FantasyManager League Alerts").
rem One poll per run; scripts\alerts.py itself skips 1 AM - 7 AM (league time zone) and honours the ESPN back-off.
rem Read-only toward ESPN. Output is appended to cache\alerts.log (gitignored).
cd /d "%~dp0.."
if not exist cache mkdir cache
".venv\Scripts\python.exe" scripts\alerts.py --once >> cache\alerts.log 2>&1
