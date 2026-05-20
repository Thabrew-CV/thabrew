# Thabrew - PAPER dashboard on port 8081.
# Reads from data\thabrew-paper.db.
#
# Open Chrome at http://127.0.0.1:8081/v2 after the dashboard starts.
# Press Ctrl+C to stop.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..

$env:DATABASE_URL    = "sqlite+aiosqlite:///./data/thabrew-paper.db"
$env:LOG_DIR         = "./logs/paper"
$env:DASHBOARD_MODE  = "paper"

Write-Host ""
Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host "  PAPER dashboard - port 8081" -ForegroundColor Cyan
Write-Host "  Open: http://127.0.0.1:8081/v2" -ForegroundColor Cyan
Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host ""

.\.venv\Scripts\python.exe -m thabrew.scripts.dashboard --port 8081
