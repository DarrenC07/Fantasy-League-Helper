# OPT-IN. Creates or updates the Windows scheduled task "FantasyManager Post-Final Wake".
#   powershell -ExecutionPolicy Bypass -File scripts/install_wake_task.ps1            # install
#   powershell -ExecutionPolicy Bypass -File scripts/install_wake_task.ps1 -Remove    # remove
# The game-night task never wakes the PC, so a sleeping PC skips the ~01:30 post-final run (the morning report covers
# it 6.5 hours later). This task wakes the PC ONCE a night at 01:35 and runs the same due check, which starts the
# post-final run (or waits for ESPN's matchup rollover on Sunday nights). Windows lets the PC sleep again afterwards.
# The wake only works when "Allow wake timers" is enabled in the power plan (Windows default: on for plugged-in PCs).
param([switch]$Remove, [string]$At = "01:35")
$TaskName = "FantasyManager Post-Final Wake"
if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    "Removed '$TaskName'."
    return
}
$Root = Split-Path -Parent $PSScriptRoot
$action = New-ScheduledTaskAction -Execute (Join-Path $Root "scripts\run_game_night.cmd") -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -WakeToRun `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "Wakes the PC once a night for the post-final run (game-night due check). Proposes only; read-only toward ESPN." `
    -Force | Out-Null
"Registered '$TaskName': daily at $At, WakeToRun on."
