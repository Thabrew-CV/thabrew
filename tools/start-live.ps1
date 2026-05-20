# Thabrew - Start the LIVE bot.
# Real money, Hyperliquid mainnet, real risk.
#
# Run this in its OWN PowerShell window. Leave the window open.
# Press Ctrl+C in the window to stop the bot.
#
# Logs are written to logs\live\thabrew-main.jsonl (NOT to this terminal).
# Tail the log in a separate window if you want to watch what's happening:
#   Get-Content -Path .\logs\live\thabrew-main.jsonl -Wait -Tail 10

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..

. "$PSScriptRoot\_load_env.ps1" -EnvFile ".env.live"

Write-Host ""
Write-Host "=================================================================" -ForegroundColor Yellow
Write-Host "  Starting LIVE bot - Hyperliquid mainnet, real capital" -ForegroundColor Yellow
Write-Host "=================================================================" -ForegroundColor Yellow
Write-Host "  Logs:  logs\live\thabrew-main.jsonl" -ForegroundColor Gray
Write-Host "  Stop:  Ctrl+C in this window" -ForegroundColor Gray
Write-Host ""

.\.venv\Scripts\python.exe -m thabrew.main --mode live --phase-9-unlock-ack
