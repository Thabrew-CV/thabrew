# Thabrew - Operator reset script.
#
# What it does (in order):
#   1. Kills any leftover Python processes from previous bot runs.
#   2. Kills anything squatting on dashboard ports 8080 / 8081 / 8082.
#   3. Pulls the latest code from main.
#   4. Verifies .env.live and .env.paper exist.
#   5. Reports the result.
#
# Does NOT delete any database files - your trade history stays intact.
# Run this once when you want a clean restart. Then run start-*.ps1
# in separate PowerShell windows.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..

Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host "  Thabrew - operator reset" -ForegroundColor Cyan
Write-Host "=================================================================" -ForegroundColor Cyan

# 1. Kill leftover bot processes
Write-Host "`n[1/4] Looking for leftover Python processes..." -ForegroundColor Yellow
$pythons = Get-Process -Name python -ErrorAction SilentlyContinue
if ($pythons) {
    Write-Host "    Found $($pythons.Count) python process(es). Killing..." -ForegroundColor Yellow
    $pythons | ForEach-Object {
        try {
            Stop-Process -Id $_.Id -Force -ErrorAction Stop
            Write-Host "    Killed PID $($_.Id)" -ForegroundColor Gray
        } catch {
            Write-Host "    Could not kill PID $($_.Id) (may be a different process)" -ForegroundColor Gray
        }
    }
} else {
    Write-Host "    No leftover Python processes." -ForegroundColor Green
}

# 2. Free the dashboard ports
Write-Host "`n[2/4] Freeing dashboard ports 8080 / 8081 / 8082..." -ForegroundColor Yellow
foreach ($port in 8080, 8081, 8082) {
    $connections = Get-NetTCPConnection -LocalPort $port -ErrorAction SilentlyContinue
    if ($connections) {
        $connections | ForEach-Object {
            try {
                Stop-Process -Id $_.OwningProcess -Force -ErrorAction Stop
                Write-Host "    Killed PID $($_.OwningProcess) holding port $port" -ForegroundColor Gray
            } catch {
                Write-Host "    Port $port already free (or owner cannot be killed)" -ForegroundColor Gray
            }
        }
    } else {
        Write-Host "    Port $port already free." -ForegroundColor Green
    }
}

# 3. Pull latest code
Write-Host "`n[3/4] Pulling latest code from main..." -ForegroundColor Yellow
git pull origin main
if ($LASTEXITCODE -ne 0) {
    Write-Host "    git pull failed. Fix the error above and re-run reset." -ForegroundColor Red
    exit 1
}
Write-Host "    Code is up to date." -ForegroundColor Green

# 4. Verify .env files exist
Write-Host "`n[4/4] Checking your .env files..." -ForegroundColor Yellow
$envLive = Test-Path ".env.live"
$envPaper = Test-Path ".env.paper"
if ($envLive) {
    Write-Host "    .env.live  ... found" -ForegroundColor Green
} else {
    Write-Host "    .env.live  ... MISSING - create it before starting live!" -ForegroundColor Red
}
if ($envPaper) {
    Write-Host "    .env.paper ... found" -ForegroundColor Green
} else {
    Write-Host "    .env.paper ... MISSING - create it before starting paper!" -ForegroundColor Red
}

# 5. Make sure log + data directories exist
New-Item -ItemType Directory -Force -Path .\logs\live, .\logs\paper, .\data | Out-Null

Write-Host "`n=================================================================" -ForegroundColor Cyan
Write-Host "  Reset complete. Open 4 fresh PowerShell windows and run:" -ForegroundColor Cyan
Write-Host "=================================================================" -ForegroundColor Cyan
Write-Host "    Window 1: .\tools\start-live.ps1" -ForegroundColor White
Write-Host "    Window 2: .\tools\start-paper.ps1" -ForegroundColor White
Write-Host "    Window 3: .\tools\start-dashboard-live.ps1" -ForegroundColor White
Write-Host "    Window 4: .\tools\start-dashboard-paper.ps1" -ForegroundColor White
Write-Host ""
Write-Host "  If a window complains 'running scripts is disabled', paste this" -ForegroundColor Gray
Write-Host "  in that window first, then re-run the start script:" -ForegroundColor Gray
Write-Host "    Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass" -ForegroundColor White
Write-Host ""
Write-Host "  Then open Chrome at:" -ForegroundColor White
Write-Host "    http://127.0.0.1:8080/v2  (live)" -ForegroundColor White
Write-Host "    http://127.0.0.1:8081/v2  (paper)" -ForegroundColor White
Write-Host ""
