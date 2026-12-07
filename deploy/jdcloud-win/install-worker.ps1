<#
.SYNOPSIS
    One-command Tailnet-only WSC Worker installer for jdcloud-win (100.112.161.6).
.DESCRIPTION
    Persists worker config to a restricted-ACL `worker.env` file next to `worker.py`,
    binds strictly to the Tailscale CGNAT IP, and registers a Windows Scheduled Task.
#>
param(
    [string]$BindIP = "100.112.161.6",
    [int]$Port = 8795,
    [string]$PythonExe = "python.exe"
)
$ErrorActionPreference = "Stop"
$WorkerPy = (Resolve-Path (Join-Path $PSScriptRoot "worker.py")).Path
$EnvFile = Join-Path $PSScriptRoot "worker.env"
$Token = -join ((48..57 + 65..90 + 97..122) | Get-Random -Count 32 | ForEach-Object { [char]$_ })

Write-Host "=== WebSearchCrawl Tailnet Worker Setup ===" -ForegroundColor Cyan
Write-Host "Bind : http://${BindIP}:${Port}"
Write-Host "Token (save to main workstation env WSC_TAILNET_TOKEN): $Token" -ForegroundColor Yellow

@(
    "WSC_TAILNET_BIND=$BindIP"
    "WSC_TAILNET_PORT=$Port"
    "WSC_TAILNET_TOKEN=$Token"
) | Set-Content -Path $EnvFile -Encoding UTF8

# Restrict worker.env permissions to current user only
icacls $EnvFile /inheritance:r /grant:r "${env:USERNAME}:(R,W)" | Out-Null

$action = New-ScheduledTaskAction -Execute $PythonExe -Argument "`"$WorkerPy`"" -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName "WSCTailnetWorker" -Action $action -Trigger $trigger -Force | Out-Null
Write-Host "Registered Scheduled Task 'WSCTailnetWorker' reading $EnvFile. Set WSC_TAILNET_WORKER_URL=http://${BindIP}:${Port} on your workstation." -ForegroundColor Green
