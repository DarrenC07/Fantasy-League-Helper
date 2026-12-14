# Creates or updates the Windows scheduled task "FantasyManager League Alerts".
# Change the poll interval here (the ONLY setting), then re-run this script:
#   powershell -ExecutionPolicy Bypass -File scripts/install_alerts_task.ps1
$IntervalMinutes = 5

# Fixed by design: 7 AM to 1 AM machine time (alerts.py also checks the league time zone), never wakes the PC
# (only the 8 AM morning report does), and a run is skipped if the previous one is still going.
$TaskName = "FantasyManager League Alerts"
$Root = Split-Path -Parent $PSScriptRoot
$action = New-ScheduledTaskAction -Execute (Join-Path $Root "scripts\run_alerts.cmd") -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -Daily -At "07:00"
$trigger.Repetition = (New-ScheduledTaskTrigger -Once -At "07:00" `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration (New-TimeSpan -Hours 18)).Repetition          # 07:00 -> 01:00
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$settings.WakeToRun = $false
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "Polls ESPN league activity every $IntervalMinutes min, 7 AM-1 AM; posts new moves to Discord. Read-only." `
    -Force | Out-Null
"Registered '$TaskName': every $IntervalMinutes min, 07:00-01:00, WakeToRun off, overlapping runs skipped."
