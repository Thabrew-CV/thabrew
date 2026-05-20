# Internal helper: loads a .env file into the current PowerShell process.
# Called by start-live.ps1 / start-paper.ps1. Not for direct operator use.
#
# Usage:
#   . tools\_load_env.ps1 -EnvFile .env.live

param(
    [Parameter(Mandatory)][string]$EnvFile
)

if (-not (Test-Path $EnvFile)) {
    Write-Host "ERROR: $EnvFile not found." -ForegroundColor Red
    exit 1
}

$loaded = 0
Get-Content $EnvFile | ForEach-Object {
    if ($_ -match '^\s*#') { return }                            # comment
    if ($_ -match '^\s*$') { return }                            # blank
    if ($_ -match '^\s*([A-Z][A-Z0-9_]*)\s*=\s*(.*)\s*$') {
        $name  = $Matches[1]
        $value = $Matches[2].Trim('"').Trim("'")
        Set-Item -Path "Env:$name" -Value $value
        $loaded++
    }
}
Write-Host "[env] loaded $loaded variables from $EnvFile" -ForegroundColor Gray
