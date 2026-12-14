@echo off
rem Morning run for Windows Task Scheduler: daily report -> Discord (summary + full report attached).
rem Read-only toward ESPN. Output is appended to cache\daily.log (gitignored).
cd /d "%~dp0.."
if not exist cache mkdir cache
echo ===== %DATE% %TIME% >> cache\daily.log
".venv\Scripts\python.exe" scripts\daily.py >> cache\daily.log 2>&1
