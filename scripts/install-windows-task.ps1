# Registers a Windows Task Scheduler task that starts the Nakama scheduler at logon and at unlock (no Docker needed).
# Unlock: a shutdown cut short (lid closed mid-way) ends Nakama but leaves the session, so the next start is an unlock.
# Usage (PowerShell, from repo root):  .\scripts\install-windows-task.ps1
# Remove:                              Unregister-ScheduledTask -TaskName Nakama -Confirm:$false
param(
    [string]$TaskName = "Nakama"
)
$ErrorActionPreference = "Stop"

$repo = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $repo ".venv\Scripts\pythonw.exe"   # pythonw = no console window
if (-not (Test-Path $pythonw)) {
    throw "Not found: $pythonw. Create the venv first: python -m venv .venv; .\.venv\Scripts\pip install -e ."
}

$action   = New-ScheduledTaskAction -Execute $pythonw -Argument "-m nakama serve --ui --open" -WorkingDirectory $repo
$user     = "$env:USERDOMAIN\$env:USERNAME"
$logon    = New-ScheduledTaskTrigger -AtLogOn -User $user
# There is no New-ScheduledTaskTrigger switch for unlock: build the CIM trigger (StateChange 8 = SessionUnlock).
$unlockClass = Get-CimClass -Namespace Root/Microsoft/Windows/TaskScheduler -ClassName MSFT_TaskSessionStateChangeTrigger
$unlock   = New-CimInstance -CimClass $unlockClass -ClientOnly -Property @{ StateChange = 8; UserId = $user; Enabled = $true }
# Restart on failure; allow running on battery; never time out (it is a daemon).
# IgnoreNew: an unlock while Nakama is already running starts nothing (no second scheduler, no second browser tab).
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($logon, $unlock) -Settings $settings `
    -Description "Nakama agent fleet scheduler" -Force | Out-Null
Write-Host "Registered task '$TaskName'. Start now with: Start-ScheduledTask -TaskName $TaskName"
