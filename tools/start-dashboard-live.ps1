# Thabrew - LIVE dashboard on port 8080.
# Reads from data\thabrew-live.db.
#
# Open Chrome at http://127.0.0.1:8080/v2 after the dashboard starts.
# Press Ctrl+C to stop.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..

# Load .env.live so the dashboard's get_settings() sees the same
# ANTHROPIC_DAILY_BUDGET_USD (and other operator-tuned values) as
# the live bot. Without this the dashboard falls back to defaults
# and the LLM-today card renders against a stale budget.
. "$PSScriptRoot\_load_env.ps1" -EnvFile ".env.live"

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
