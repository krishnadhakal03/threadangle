# render_remotion_segment.ps1 — render ONE Remotion segment (Phase 4, Gate 2).
#
# The single command that renders a Remotion segment, with the render
# lockfile + workspace TMPDIR discipline (the laptop equivalent of the
# ~/workspace/.render_lock convention from this project's history):
#
#   * ONE render at a time: a lockfile is created before the render
#     and released in a `finally` after it. A second render that finds
#     the lockfile REFUSES with the holder named — two concurrent
#     renders OOM each other (16 GB RAM, headless Chromium + ffmpeg).
#     Re-run with -Force ONLY if you are sure no render is running
#     (a previous render that died holding the lock).
#   * Workspace temp, never system /tmp: TMPDIR/TEMP/TMP are set to
#     the workspace temp dir for the child process, so Chromium
#     profiles and bundler caches land under the repo, not the system
#     temp. (On Windows Chromium honors %TEMP%; TMPDIR is set too so
#     the same discipline reads the same on every platform.)
#   * Light + chunked, like every render in this project: muted jpeg
#     frames, concurrency 1.
#
# This ships even if Gate 1 rejects Remotion — it documents the
# discipline and is harmless without it (it refuses with a named
# error when the remotion/ package is absent). It is a discipline
# wrapper only: the segment contract and templates arrive in Gates
# 3–4, only if Gate 1 adopts Remotion.
#
# Usage (from anywhere — paths default from the script):
#   .\scripts\render_remotion_segment.ps1 -Composition BenchmarkProbe -Out C:\temp\probe.mp4
#   .\scripts\render_remotion_segment.ps1 -Composition TitleCard -Out C:\temp\title.mp4 -Frames "0-89"
#   .\scripts\render_remotion_segment.ps1 -Composition TitleCard -Out C:\temp\title.mp4 -ExtraArgs "--overwrite"
#
# Exit codes: 0 = segment rendered + output exists; 1 = refused
# (lock held, remotion/ missing, node/npx missing) or render failed
# (the render's own exit code is reported, the lock is still released).
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Composition,
    [Parameter(Mandatory)][string]$Out,
    [string]$Frames = "",
    [string]$TempDir = "",
    [string]$LockFile = "",
    [switch]$Force,
    [string]$ExtraArgs = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$RemotionDir = Join-Path $RepoRoot "remotion"

# --- Refuse when the Remotion package is absent (harmless without it) -------
if (-not (Test-Path (Join-Path $RemotionDir "package.json"))) {
    Write-Error "[remotion-render] ERROR: no Remotion package at $RemotionDir (package.json missing). This script is a discipline wrapper only — install the remotion/ package first (docs/PHASE4_REMOTION_BENCHMARK.md) or skip the render."
    exit 1
}
if (-not (Get-Command npx -ErrorAction SilentlyContinue)) {
    Write-Error "[remotion-render] ERROR: 'npx' was not found on PATH. Install Node.js 20.19+ / 22.13+ / 24+ and re-run."
    exit 1
}

# --- Workspace temp dir (never system /tmp) ---------------------------------
if (-not $TempDir) {
    if ($env:REMOTION_TMPDIR) { $TempDir = $env:REMOTION_TMPDIR }
    else { $TempDir = Join-Path $RepoRoot "tmp_remotion" }
}
New-Item -ItemType Directory -Force -Path $TempDir | Out-Null
if (-not $LockFile) { $LockFile = Join-Path $TempDir ".render_lock" }

# --- Lockfile: one render at a time ------------------------------------------
if ((Test-Path -LiteralPath $LockFile) -and -not $Force) {
    $holder = "(unreadable)"
    try { $holder = (Get-Content -LiteralPath $LockFile -Raw).Trim() } catch {}
    Write-Error "[remotion-render] ERROR: another render holds the lock ($LockFile): $holder. Refusing — two concurrent renders OOM each other. Wait for it to finish, or re-run with -Force ONLY if you are sure no render is running."
    exit 1
}
if ((Test-Path -LiteralPath $LockFile) -and $Force) {
    Write-Warning "[remotion-render] WARNING: -Force removing a held lockfile ($LockFile). Only safe when no render is actually running."
    Remove-Item -LiteralPath $LockFile -Force
}
$LockContent = "$env:USERNAME@$env:COMPUTERNAME | $Composition | $(Get-Date -Format o)"
Set-Content -LiteralPath $LockFile -Value $LockContent -NoNewline

# --- Render (lock released in `finally`, success or failure) -----------------
$RenderArgs = @("remotion", "render", $Composition, $Out, "--concurrency=1", "--image-format=jpeg", "--muted")
if ($Frames) { $RenderArgs += @("--frames", $Frames) }
if ($ExtraArgs) { $RenderArgs += $ExtraArgs.Split(" ", [System.StringSplitOptions]::RemoveEmptyEntries) }
try {
    $env:TMPDIR = $TempDir
    $env:TEMP = $TempDir
    $env:TMP = $TempDir
    Write-Host "[remotion-render] lock: $LockFile"
    Write-Host "[remotion-render] temp: $TempDir (TMPDIR/TEMP/TMP)"
    Write-Host "[remotion-render] npx $($RenderArgs -join ' ')"
    Push-Location $RemotionDir
    try {
        & npx @RenderArgs
        if ($LASTEXITCODE -ne 0) { throw "npx remotion render exited with code $LASTEXITCODE" }
    } finally {
        Pop-Location
    }
    if (-not (Test-Path -LiteralPath $Out -PathType Leaf)) {
        throw "render exited 0 but no output file exists: $Out"
    }
    $Size = (Get-Item -LiteralPath $Out).Length
    Write-Host "[remotion-render] OK: $Out ($Size bytes)"
    exit 0
} catch {
    Write-Error "[remotion-render] FAILED: $_"
    exit 1
} finally {
    Remove-Item -LiteralPath $LockFile -Force -ErrorAction SilentlyContinue
    Write-Host "[remotion-render] lock released."
}
