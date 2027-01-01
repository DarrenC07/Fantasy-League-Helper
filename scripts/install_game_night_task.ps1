# Creates or updates the Windows scheduled task "FantasyManager Game-Night Runs".
#   powershell -ExecutionPolicy Bypass -File scripts/install_game_night_task.ps1
# Every 5 min, all day, it runs a cheap due check (scripts/game_night.py): the post-final run (~01:30 league time)
# and the pre-lock re-checks (45 min before each tip cluster) happen only when due, from the live slate.
# Never wakes the PC (a missed post-final run is left to the morning report), and a run still going skips the next.
$IntervalMinutes = 5
$TaskName = "FantasyManager Game-Night Runs"
$Root = Split-Path -Parent $PSScriptRoot
$action = New-ScheduledTaskAction -Execute (Join-Path $Root "scripts\run_game_night.cmd") -WorkingDirectory $Root
# One trigger that repeats without an end. A daily trigger with a 24-hour repeat hands over to a new repeat at 00:00.
# That normally works, but on Jan 1 2027 Windows refreshed its clock at that second, ran the task once more at 00:05 and
# then never again (next run time shown, every run missed). A clock refresh in the middle of a repeat did no harm.
$trigger = New-ScheduledTaskTrigger -Once -At "00:00" -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$settings.WakeToRun = $false
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "Post-final run and pre-lock re-checks from the live NBA slate; due check every $IntervalMinutes min. Proposes only; read-only toward ESPN." `
    -Force | Out-Null
"Registered '$TaskName': due check every $IntervalMinutes min, all day, WakeToRun off, overlapping runs skipped."
