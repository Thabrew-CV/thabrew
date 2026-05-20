# Thabrew · Tail the LIVE bot log.
# Streams new log lines as the bot writes them.
# Press Ctrl+C to stop.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..

$logPath = ".\logs\live\thabrew-main.jsonl"
if (-not (Test-Path $logPath)) {
    Write-Host "Log file does not exist yet: $logPath" -ForegroundColor Yellow
    Write-Host "Start the live bot first (pwsh tools\start-live.ps1)." -ForegroundColor Yellow
    Write-Host "Waiting for the file to appear..." -ForegroundColor Gray
    while (-not (Test-Path $logPath)) { Start-Sleep -Seconds 2 }
}

Write-Host ""
Write-Host "=== Tailing logs\live\thabrew-main.jsonl ===" -ForegroundColor Yellow
Write-Host ""

Get-Content -Path $logPath -Wait -Tail 30
