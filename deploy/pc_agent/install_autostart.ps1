# Starts the GPU agent at every Windows logon, without any window (pythonw.exe),
# through Task Scheduler. It restarts by itself if it stops, and logs to gpu_agent.log
# in the repository folder.
#
# Run once from the repository folder, in PowerShell:
#   powershell -ExecutionPolicy Bypass -File deploy\pc_agent\install_autostart.ps1
# Remove:
#   powershell -ExecutionPolicy Bypass -File deploy\pc_agent\install_autostart.ps1 -Remove

param([switch]$Remove)

$ErrorActionPreference = "Stop"
$TaskName = "Blink GPU agent"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Pythonw = Join-Path $Repo ".venv\Scripts\pythonw.exe"
# Full account name (COMPUTER\user or DOMAIN\user): a bare user name is rejected by
# Task Scheduler on PCs signed in with a Microsoft account.
$Me = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed the scheduled task '$TaskName'."
    exit 0
}

if (-not (Test-Path $Pythonw)) {
    Write-Host "Not found: $Pythonw"
    Write-Host "Run 'uv sync' in $Repo first, then run this script again."
    exit 1
}

# The old Startup-folder shortcut would start a second copy (it opens a console window).
Get-ChildItem ([Environment]::GetFolderPath("Startup")) -Filter "*gpu_agent*" -ErrorAction SilentlyContinue |
    ForEach-Object { Remove-Item $_.FullName; Write-Host "Removed old startup shortcut: $($_.Name)" }

$action = New-ScheduledTaskAction -Execute $Pythonw `
    -Argument "-m blink_describer.gpu_agent --log-file gpu_agent.log" -WorkingDirectory $Repo
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $Me
$trigger.Delay = "PT30S"   # let the network and the NVIDIA driver come up
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $Me -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "GPU status agent for the Blink describer on the Raspberry Pi" `
    -Force | Out-Null

# Stop a copy started by hand (console window) before starting the task.
Get-CimInstance Win32_Process -Filter "Name like 'python%.exe'" |
    Where-Object { $_.CommandLine -like "*blink_describer.gpu_agent*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force; Write-Host "Stopped running agent (PID $($_.ProcessId))" }

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 5
$listening = Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue
if ($listening) {
    Write-Host "OK: '$TaskName' installed and running (port 8765). It starts at every logon."
} else {
    Write-Host "Task installed but the agent is not listening yet: see $Repo\gpu_agent.log"
}
