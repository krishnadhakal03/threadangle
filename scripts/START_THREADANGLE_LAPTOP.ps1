# ThreadAngle - start the whole app on a local Windows machine (OMEN laptop).
# Backend: http://127.0.0.1:8000  (docs: http://127.0.0.1:8000/docs)
# Frontend: https://localhost:5173  (Vite dev server, self-signed cert - accept it once in the browser)
# Logs: <repo>\logs\backend-<timestamp>.log and frontend-<timestamp>.log
# Stop: Ctrl+C in each window, or just close the two windows.
#
# Usage: right-click -> Run with PowerShell, or from a PowerShell prompt:
#   powershell -ExecutionPolicy Bypass -File .\scripts\START_THREADANGLE_LAPTOP.ps1
#
# Local-mode env (set for the backend process ONLY - the repo defaults stay
# dry-run/off, so the frozen live site keeps its behaviour):
#   VIDEO_GENERATION_DRY_RUN=0, ENABLE_SERVER_VIDEO_RENDERING=1

# -- Repo location ------------------------------------------------------------
# OVERRIDE: leave empty to auto-detect (the script lives in <repo>\scripts\,
# so the repo root is its parent folder). Set this ONLY if you moved the
# script out of the repo, e.g. $RepoRootOverride = "D:\code\threadangle".
$RepoRootOverride = ""

if ($RepoRootOverride -ne "") {
    $RepoRoot = $RepoRootOverride
} else {
    $RepoRoot = Split-Path -Parent $PSScriptRoot
}
$BackendDir  = Join-Path $RepoRoot "backend"
$FrontendDir = Join-Path $RepoRoot "frontend"
$LogDir      = Join-Path $RepoRoot "logs"
$Timestamp   = Get-Date -Format "yyyyMMdd-HHmmss"
$BackendLog  = Join-Path $LogDir "backend-$Timestamp.log"
$FrontendLog = Join-Path $LogDir "frontend-$Timestamp.log"

$ErrorActionPreference = "Stop"

function Fail($msg) { Write-Error $msg; exit 1 }

# -- Pre-flight checks --------------------------------------------------------
if (-not (Test-Path $BackendDir))  { Fail "Backend folder not found at $BackendDir - fix `$RepoRootOverride and re-run." }
if (-not (Test-Path $FrontendDir)) { Fail "Frontend folder not found at $FrontendDir - fix `$RepoRootOverride and re-run." }

foreach ($cmd in @("python", "node", "npm", "ffmpeg")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        Fail "'$cmd' was not found on PATH. Install it, restart PowerShell, and re-run this script."
    }
}
Write-Host "python:  $(python --version 2>&1)"
# -- Node floor (Phase 4, Gate 2) -------------------------------------------
# Remotion's templates require ^20.19.0 || ^22.13.0 || >=24. An older
# Node fails LATER with a mysterious render error - so the launcher
# refuses HERE with a named message instead.
function Test-NodeVersionFloor([string]$VersionString) {
    # Returns $true when $VersionString ("v20.19.0") passes the floor.
    if ($VersionString -notmatch '^v?(\d+)\.(\d+)\.(\d+)') { return $false }
    $major = [int]$Matches[1]; $minor = [int]$Matches[2]
    if ($major -eq 20) { return $minor -ge 19 }
    if ($major -eq 22) { return $minor -ge 13 }
    if ($major -ge 24) { return $true }
    return $false
}
$NodeVersion = (node --version).Trim()
if (-not (Test-NodeVersionFloor $NodeVersion)) {
    Fail "Node $NodeVersion is below the ThreadAngle floor (20.19+ / 22.13+ / 24+). Install Node 20.19+, 22.13+ or 24+ (https://nodejs.org) and re-run - an older Node fails later with a mysterious Remotion render error instead of this message."
}
Write-Host "node:    $NodeVersion (floor OK: 20.19+ / 22.13+ / 24+)"
Write-Host "ffmpeg:  $((ffmpeg -version | Select-Object -First 1))"

if (-not (Test-Path (Join-Path $BackendDir ".env"))) {
    Write-Warning "backend\.env not found - copy backend\.env.example to backend\.env and fill the REQUIRED keys first. Starting anyway with built-in defaults (Stripe stays disabled)."
}
if (-not (Test-Path (Join-Path $FrontendDir ".env"))) {
    Write-Warning "frontend\.env not found - copy frontend\.env.example to frontend\.env (VITE_API_URL=http://127.0.0.1:8000) so the UI talks to this backend."
}

foreach ($port in @(8000, 5173)) {
    $listener = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($listener) {
        $proc = Get-Process -Id $listener.OwningProcess -ErrorAction SilentlyContinue
        Fail "Port $port is already in use (process: $($proc.ProcessName) PID $($listener.OwningProcess)). Stop that process first, or change the port."
    }
}

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$env:THREADANGLE_BACKEND_LOG  = $BackendLog
$env:THREADANGLE_FRONTEND_LOG = $FrontendLog

# -- Backend window -----------------------------------------------------------
# Single-quoted here-string: $vars stay literal and expand in the CHILD window.
$backendCmd = @'
cd "$env:THREADANGLE_BACKEND_DIR"
if (-not (Test-Path 'venv')) { python -m venv venv }
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt --quiet
$env:VIDEO_GENERATION_DRY_RUN = "0"
$env:ENABLE_SERVER_VIDEO_RENDERING = "1"
uvicorn main:app --host 127.0.0.1 --port 8000 *>> "$env:THREADANGLE_BACKEND_LOG"
'@
$env:THREADANGLE_BACKEND_DIR = $BackendDir
# -ExecutionPolicy Bypass: the child window gets the machine default policy,
# which would otherwise block .\venv\Scripts\Activate.ps1.
Start-Process powershell -ArgumentList "-ExecutionPolicy", "Bypass", "-NoExit", "-Command", $backendCmd

# -- Frontend window ----------------------------------------------------------
$frontendCmd = @'
cd "$env:THREADANGLE_FRONTEND_DIR"
if (-not (Test-Path 'node_modules')) { npm install }
npm run dev *>> "$env:THREADANGLE_FRONTEND_LOG"
'@
$env:THREADANGLE_FRONTEND_DIR = $FrontendDir
Start-Process powershell -ArgumentList "-ExecutionPolicy", "Bypass", "-NoExit", "-Command", $frontendCmd

Write-Host ""
Write-Host "ThreadAngle starting - backend http://127.0.0.1:8000/docs , frontend https://localhost:5173" -ForegroundColor Green
Write-Host "Logs: $BackendLog" -ForegroundColor Cyan
Write-Host "      $FrontendLog" -ForegroundColor Cyan
Write-Host "If the backend exits at once, read its window / log: the usual causes are a missing key in backend\.env (see backend\.env.example) or a port already in use." -ForegroundColor Yellow
Write-Host "Stop: Ctrl+C in each window (or close the windows)." -ForegroundColor Yellow
