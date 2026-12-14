# Registers the per-user scheduled task "Hermes Bridge Watcher" that keeps
# pull.py --watch running on a Windows host that the peer cannot reach by SSH.
#
# Triggers: at logon of the current user, plus a time trigger that repeats
# every minute. RestartCount/RestartInterval did NOT restart a killed watcher
# process in testing, hence the repetition trigger. A second start while the
# watcher runs is harmless: MultipleInstances IgnoreNew skips it, and pull.py
# holds a lock file so a second watcher exits at once.
#
# Run in a normal (not elevated) PowerShell as the user that runs Hermes.
param(
    [string]$BridgeDir = (Join-Path $env:USERPROFILE ".hermes\bridge")
)
$ErrorActionPreference = "Stop"

$pythonw = (Get-Command pythonw.exe).Source
$pullPy = Join-Path $BridgeDir "pull.py"
if (-not (Test-Path $pullPy)) { throw "pull.py not found in $BridgeDir" }

$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$pullPy`" --watch" `
    -WorkingDirectory $BridgeDir
$atLogOn = New-ScheduledTaskTrigger -AtLogOn -User $user
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date) `
    -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask -TaskName "Hermes Bridge Watcher" -Action $action `
    -Trigger @($atLogOn, $repeat) -Settings $settings -Principal $principal -Force
