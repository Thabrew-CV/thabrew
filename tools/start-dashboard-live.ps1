# Thabrew - LIVE dashboard on port 8080.
# Reads from data\thabrew-live.db.
#
# Open Chrome at http://127.0.0.1:8080/v2 after the dashboard starts.
# Press Ctrl+C to stop.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..

$env:DATABASE_URL    = "sqlite+aiosqlite:///./data/thabrew-live.db"
$env:LOG_DIR         = "./logs/live"
$env:DASHBOARD_MODE  = "live"

Write-Host ""
Write-Host "=================================================================" -ForegroundColor Yellow
Write-Host "  LIVE dashboard - port 8080" -ForegroundColor Yellow
Write-Host "  Open: http://127.0.0.1:8080/v2" -ForegroundColor Yellow
Write-Host "=================================================================" -ForegroundColor Yellow
Write-Host ""

.\.venv\Scripts\python.exe -m thabrew.scripts.dashboard --port 8080
