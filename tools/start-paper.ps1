# Thabrew · Start the PAPER bot.
# Testnet, no real money, parallel shadow to the live bot.
#
# Run this in its OWN PowerShell window. Leave open.
# Press Ctrl+C to stop.
#
# Logs: logs\paper\thabrew-main.jsonl
# Tail in another window:
#   Get-Content -Path .\logs\paper\thabrew-main.jsonl -Wait -Tail 10

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..

. "$PSScriptRoot\_load_env.ps1" -EnvFile ".env.paper"

Write-Host ""
Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host "  Starting PAPER bot — Hyperliquid testnet, no real money" -ForegroundColor Cyan
Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host "  Logs:  logs\paper\thabrew-main.jsonl" -ForegroundColor Gray
Write-Host "  Stop:  Ctrl+C in this window" -ForegroundColor Gray
Write-Host ""

.\.venv\Scripts\python.exe -m thabrew.main --mode paper
