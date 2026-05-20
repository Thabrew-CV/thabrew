# Thabrew · Tail the PAPER bot log.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..

$logPath = ".\logs\paper\thabrew-main.jsonl"
if (-not (Test-Path $logPath)) {
    Write-Host "Log file does not exist yet: $logPath" -ForegroundColor Yellow
    Write-Host "Start the paper bot first (pwsh tools\start-paper.ps1)." -ForegroundColor Yellow
    Write-Host "Waiting for the file to appear..." -ForegroundColor Gray
    while (-not (Test-Path $logPath)) { Start-Sleep -Seconds 2 }
}

Write-Host ""
Write-Host "=== Tailing logs\paper\thabrew-main.jsonl ===" -ForegroundColor Cyan
Write-Host ""

Get-Content -Path $logPath -Wait -Tail 30
