# ThreadAngle Phase 3 — Gate 0 laptop GPU smoke test (OMEN-ONLY).
#
# Proves the GPU foundation BEFORE any model work. If any check fails,
# Phase 3 STOPS — no downloads, no installs, no further work until the
# foundation is fixed (Phase 3 plan §4, Gate 0).
#
# Run from the repo root on the OMEN laptop, in PowerShell:
#   powershell -ExecutionPolicy Bypass -File .\scripts\gpu_smoke_test.ps1
#
# What it does:
#   * Creates/uses the SEPARATE backend\venv-gpu venv (never the base venv)
#     and installs torch cu128 into it ONLY if a CUDA torch build is not
#     already present — it never reinstalls a working torch blindly.
#   * Runs checks S1–S6 exactly as the plan defines them. Each check prints
#     PASS/FAIL with its actual output.
#   * Writes the full record to logs\gpu-smoke-test-<timestamp>.txt.
#   * On failure of any check it prints the plan's fix hint and exits 1.
#
# What it does NOT do: install anything except the torch venv step, and it
# never downloads models. The torch version that passes S4 is the version
# Gate 1 pins in backend/requirements-gpu.txt (floor 2.9.1+cu128).

# ── Repo location ────────────────────────────────────────────────────────────
# The script lives in <repo>\scripts\, so the repo root is its parent folder.
# Fallback: the current directory, if it contains a backend\ folder.
$RepoRootOverride = ""

if ($RepoRootOverride -ne "") {
    $RepoRoot = $RepoRootOverride
} elseif (Test-Path (Join-Path (Split-Path -Parent $PSScriptRoot) "backend")) {
    $RepoRoot = Split-Path -Parent $PSScriptRoot
} elseif (Test-Path (Join-Path (Get-Location) "backend")) {
    $RepoRoot = (Get-Location).Path
} else {
    Write-Error "Could not find the repo root (no backend\ folder next to scripts\ or in the current directory). Run this script from the ThreadAngle repo root."
    exit 1
}
$BackendDir = Join-Path $RepoRoot "backend"
$LogDir     = Join-Path $RepoRoot "logs"
$Timestamp  = Get-Date -Format "yyyyMMdd-HHmmss"
$LogFile    = Join-Path $LogDir "gpu-smoke-test-$Timestamp.txt"

$ErrorActionPreference = "Stop"

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

# Every line goes to the console AND to the log file.
function Write-Log {
    param([string]$Text = "", [string]$Color = "")
    if ($Color -ne "") { Write-Host $Text -ForegroundColor $Color } else { Write-Host $Text }
    Add-Content -Path $LogFile -Value $Text
}

function Write-LogLines {
    param([string]$Text)
    foreach ($line in ($Text -split "`r?`n")) { Write-Log $line }
}

# Per-check result tracking. $script:FailedChecks holds the IDs (S1..S6)
# of every check that failed, so the end of the run can print each fix hint.
$script:FailedChecks = @()

function Pass {
    param([string]$Check, [string]$Detail)
    Write-Log "[$Check] PASS — $Detail" -Color Green
}

function Fail-Check {
    param([string]$Check, [string]$Detail)
    Write-Log "[$Check] FAIL — $Detail" -Color Red
    $script:FailedChecks += $Check
}

# Fix hints, straight from the plan (§4 Gate 0). Printed at the end for
# every check that failed; the run exits non-zero.
$FixHints = @{
    S1 = "S1 fix: if nvidia-smi shows the Radeon 610M iGPU only, set Windows Graphics Settings -> python.exe -> High performance (NVIDIA) and re-check. If nvidia-smi is missing or the driver is older than 621.47, install/update the NVIDIA Studio driver (621.47+) from nvidia.com."
    S2 = "S2 fix: install Python 3.10-3.14 64-bit from python.org (the backend uses 3.12) and make sure `python` on PATH is that install."
    S3 = "S3 fix: install a full ffmpeg build with NVENC (gyan.dev full build) and make sure `ffmpeg` on PATH is that build. The gate fails until h264_nvenc is listed."
    S4 = "S4 fix: update the NVIDIA driver, or reinstall torch cu128 in backend\venv-gpu (delete the venv and re-run this script). Never 'install an older torch and hope'."
    S5 = "S5 fix: if total VRAM is far below ~8192 MB, the GPU may be the wrong device (Radeon iGPU) — see the S1 fix. Record the exact number either way; it is the VRAM budget every later gate works against."
    S6 = "S6 fix: free at least 30 GB on C: (models total ~25 GB + working space). Move files off C: or uninstall unused apps, then re-run."
}

Write-Log "ThreadAngle Phase 3 — Gate 0 GPU smoke test"
Write-Log "Repo root: $RepoRoot"
Write-Log "Log file:  $LogFile"
Write-Log "Started:   $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
Write-Log ""

# ── Pre-flight: python + ffmpeg must exist at all ────────────────────────────
foreach ($cmd in @("python", "ffmpeg")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        Write-Log "FATAL: '$cmd' was not found on PATH. Install it, restart PowerShell, and re-run this script." -Color Red
        Write-Log "Gate 0: FAILED (pre-flight)" -Color Red
        exit 1
    }
}

# ── Torch install (part of Gate 0, before S4) ────────────────────────────────
# SEPARATE venv-gpu, never the base venv. Install only if a CUDA torch
# build is not already present — never reinstall blindly.
$VenvDir    = Join-Path $BackendDir "venv-gpu"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"

if (-not (Test-Path $VenvPython)) {
    Write-Log "Creating GPU venv: $VenvDir"
    python -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        Write-Log "FATAL: failed to create backend\venv-gpu (python -m venv exited $LASTEXITCODE)." -Color Red
        Write-Log "Gate 0: FAILED (venv creation)" -Color Red
        exit 1
    }
}

$TorchCuda = & $VenvPython -c "import torch; print(torch.version.cuda)" 2>$null
if (($LASTEXITCODE -ne 0) -or ([string]::IsNullOrWhiteSpace($TorchCuda)) -or ($TorchCuda.Trim() -eq "None")) {
    Write-Log "No CUDA torch build in backend\venv-gpu (check output: '$TorchCuda'). Installing torch cu128 — this is the only install this script performs."
    & $VenvPython -m pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu128
    if ($LASTEXITCODE -ne 0) {
        Write-Log "FATAL: torch cu128 install failed (pip exited $LASTEXITCODE). Check the pip output above and re-run." -Color Red
        Write-Log "Gate 0: FAILED (torch install)" -Color Red
        exit 1
    }
    $TorchCuda = & $VenvPython -c "import torch; print(torch.version.cuda)" 2>$null
    Write-Log "torch CUDA version after install: $TorchCuda"
} else {
    Write-Log "CUDA torch already present in backend\venv-gpu (torch.version.cuda = $($TorchCuda.Trim())). Skipping install."
}
Write-Log ""

# ── S1: nvidia-smi shows RTX 5070 Laptop, ~8GB VRAM, driver 621.47+ ─────────
Write-Log "--- S1: nvidia-smi ---"
if (-not (Get-Command nvidia-smi -ErrorAction SilentlyContinue)) {
    Fail-Check "S1" "nvidia-smi not found on PATH — no NVIDIA driver/GPU visible to this shell."
} else {
    $SmiFull = nvidia-smi 2>&1 | Out-String
    Write-LogLines $SmiFull
    $GpuInfo = (nvidia-smi --query-gpu=name,driver_version,memory.total --format=csv,noheader 2>&1) -join ""
    Write-Log "query: $GpuInfo"
    $m = [regex]::Match($GpuInfo, '^(.*?),\s*([\d.]+),\s*(\d+)\s*MiB')
    if (-not $m.Success) {
        Fail-Check "S1" "could not parse nvidia-smi query output: '$GpuInfo'"
    } else {
        $GpuName   = $m.Groups[1].Value.Trim()
        $DriverVer = [version]$m.Groups[2].Value
        $VramMiB   = [int]$m.Groups[3].Value
        $ok = $true
        if ($GpuName -notmatch "RTX 5070") { $ok = $false; Write-Log "  expected an RTX 5070 Laptop GPU, got: $GpuName" }
        if ($DriverVer -lt [version]"621.47") { $ok = $false; Write-Log "  driver $DriverVer is older than the 621.47 minimum" }
        if ($VramMiB -lt 7000) { $ok = $false; Write-Log "  total VRAM ${VramMiB} MiB is far below the expected ~8192 MiB" }
        if ($ok) { Pass "S1" "$GpuName, driver $DriverVer, ${VramMiB} MiB VRAM" }
        else     { Fail-Check "S1" "$GpuName, driver $DriverVer, ${VramMiB} MiB VRAM — see notes above" }
    }
}
Write-Log ""

# ── S2: python 3.10–3.14, 64-bit ─────────────────────────────────────────────
Write-Log "--- S2: python version + 64-bit ---"
$PyVersionOut = (python --version 2>&1) -join ""
Write-Log "python --version: $PyVersionOut"
$Bits = (python -c "import struct; print(struct.calcsize('P') * 8)" 2>&1) -join ""
Write-Log "pointer size: ${Bits}-bit"
$vm = [regex]::Match($PyVersionOut, 'Python (\d+)\.(\d+)\.(\d+)')
if (-not $vm.Success) {
    Fail-Check "S2" "could not parse python version from: '$PyVersionOut'"
} else {
    $Minor = [int]$vm.Groups[2].Value
    $PyVer = "$($vm.Groups[1].Value).$($vm.Groups[2].Value).$($vm.Groups[3].Value)"
    $ok = $true
    if (($vm.Groups[1].Value -ne "3") -or ($Minor -lt 10) -or ($Minor -gt 14)) { $ok = $false; Write-Log "  Python $PyVer is outside the 3.10-3.14 range" }
    if ($Bits.Trim() -ne "64") { $ok = $false; Write-Log "  Python is ${Bits}-bit, not 64-bit" }
    if ($ok) { Pass "S2" "Python $PyVer, 64-bit" }
    else     { Fail-Check "S2" "Python $PyVer, ${Bits}-bit" }
}
Write-Log ""

# ── S3: ffmpeg present AND h264_nvenc listed ────────────────────────────────
Write-Log "--- S3: ffmpeg + NVENC encoder ---"
$FfmpegFirst = (ffmpeg -version 2>&1 | Select-Object -First 1) -join ""
Write-Log "ffmpeg: $FfmpegFirst"
$Nvenc = ffmpeg -encoders 2>&1 | Select-String -Pattern "h264_nvenc"
if ($Nvenc) {
    Write-LogLines ($Nvenc -join "`n")
    Pass "S3" "ffmpeg present, h264_nvenc listed"
} else {
    Fail-Check "S3" "ffmpeg present but h264_nvenc NOT listed by 'ffmpeg -encoders' — this build has no NVENC support."
}
Write-Log ""

# ── S4 + S5: torch probe (backend\scripts\gpu_probe.py, venv-gpu python) ────
Write-Log "--- S4/S5: torch probe (backend\scripts\gpu_probe.py) ---"
$ProbePath = Join-Path $BackendDir "scripts\gpu_probe.py"
if (-not (Test-Path $ProbePath)) {
    Fail-Check "S4" "probe script missing: $ProbePath — pull the latest repo state and re-run."
    Fail-Check "S5" "probe script missing: $ProbePath — pull the latest repo state and re-run."
} else {
    $ProbeOut = & $VenvPython $ProbePath 2>&1 | Out-String
    $ProbeExit = $LASTEXITCODE
    Write-LogLines $ProbeOut
    Write-Log "probe exit code: $ProbeExit"
    $TorchVersion = ([regex]::Match($ProbeOut, 'torch version:\s*(\S+)')).Groups[1].Value
    $CudaAvail    = ([regex]::Match($ProbeOut, 'cuda available:\s*(\S+)')).Groups[1].Value
    $DeviceName   = ([regex]::Match($ProbeOut, 'device name:\s*(.+)')).Groups[1].Value.Trim()
    $TotalMB      = ([regex]::Match($ProbeOut, 'total memory MB:\s*(\d+)')).Groups[1].Value
    if (($ProbeExit -eq 0) -and ($CudaAvail -eq "True") -and ($DeviceName -match "RTX 5070")) {
        Pass "S4" "torch $TorchVersion, cuda available = True, device = $DeviceName"
    } else {
        Fail-Check "S4" "torch $TorchVersion, cuda available = $CudaAvail, device = $DeviceName, probe exit = $ProbeExit — expected a torch version, True, and 'NVIDIA GeForce RTX 5070 Laptop GPU'."
    }
    if ($TotalMB -ne "") {
        $TotalMBInt = [int]$TotalMB
        if (($TotalMBInt -ge 7000) -and ($TotalMBInt -le 9000)) {
            Pass "S5" "total VRAM = $TotalMB MB (expected ~8192 MB)"
        } else {
            Fail-Check "S5" "total VRAM = $TotalMB MB — expected ~8192 MB."
        }
    } else {
        Fail-Check "S5" "probe did not report total memory (output above)."
    }
    if ($TorchVersion -ne "") {
        Write-Log "NOTE: the torch version that passes S4 is the version Gate 1 pins in backend\requirements-gpu.txt (floor 2.9.1+cu128)."
    }
}
Write-Log ""

# ── S6: ≥ 30 GB free on C: ──────────────────────────────────────────────────
Write-Log "--- S6: free disk on C: ---"
$DriveC = Get-PSDrive C -ErrorAction SilentlyContinue
if (-not $DriveC) {
    Fail-Check "S6" "could not read drive C: (Get-PSDrive C returned nothing)."
} else {
    $FreeGB = [math]::Round($DriveC.Free / 1GB, 2)
    Write-Log "C: free: $FreeGB GB (total $([math]::Round($DriveC.Used / 1GB + $FreeGB, 2)) GB)"
    if ($FreeGB -ge 30) { Pass "S6" "$FreeGB GB free on C: (>= 30 GB)" }
    else                { Fail-Check "S6" "only $FreeGB GB free on C: — need >= 30 GB." }
}
Write-Log ""

# ── Verdict ──────────────────────────────────────────────────────────────────
Write-Log "Finished: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
if ($script:FailedChecks.Count -eq 0) {
    Write-Log "Gate 0: ALL CHECKS PASSED (S1-S6)" -Color Green
    Write-Log "Record the torch version from S4 above — Gate 1 pins it in backend\requirements-gpu.txt."
    Write-Log "Full record: $LogFile"
    exit 0
} else {
    Write-Log "Gate 0: FAILED — failed checks: $($script:FailedChecks -join ', ')" -Color Red
    Write-Log "Phase 3 STOPS until the foundation is fixed. Fix hints:"
    foreach ($c in $script:FailedChecks) { Write-Log "  $($FixHints[$c])" -Color Yellow }
    Write-Log "Full record: $LogFile"
    exit 1
}
