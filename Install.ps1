[CmdletBinding()]
param(
    [switch]$AllowPublicNvidia,
    [switch]$DryRun,
    [switch]$Restore,
    [string]$Python,
    [string]$UserHome = $env:USERPROFILE,
    [string]$CodexHome = $env:CODEX_HOME
)
$ErrorActionPreference = 'Stop'
if ([string]::IsNullOrWhiteSpace($UserHome)) {
    $UserHome = [Environment]::GetFolderPath('UserProfile')
}

$candidates = @()
if ($Python) {
    $candidates += @{ Exe = $Python; Prefix = @() }
} else {
    $runtimeHome = if ($env:USERPROFILE) { $env:USERPROFILE } else { $UserHome }
    $bundled = Join-Path $runtimeHome '.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe'
    if (Test-Path -LiteralPath $bundled -PathType Leaf) {
        $candidates += @{ Exe = $bundled; Prefix = @() }
    }
    $launcher = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($launcher) { $candidates += @{ Exe = $launcher.Source; Prefix = @('-3') } }
    $pythonPath = Get-Command python -CommandType Application -ErrorAction SilentlyContinue |
        Where-Object { $_.Source -notmatch '[\\/]Microsoft[\\/]WindowsApps[\\/]' } | Select-Object -First 1
    if ($pythonPath) { $candidates += @{ Exe = $pythonPath.Source; Prefix = @() } }
}

foreach ($candidate in $candidates) {
    $exe = $candidate.Exe
    $prefix = $candidate.Prefix
    try {
        & $exe @prefix -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>$null
        if ($LASTEXITCODE -ne 0) { continue }
    } catch { continue }
    $installerArgs = @('--user-home', $UserHome)
    if ($CodexHome) { $installerArgs += @('--codex-home', $CodexHome) }
    if ($AllowPublicNvidia) { $installerArgs += '--allow-public-nvidia' }
    if ($DryRun) { $installerArgs += '--dry-run' }
    if ($Restore) { $installerArgs += '--restore' }
    & $exe @prefix -X utf8 -B (Join-Path $PSScriptRoot 'install.py') @installerArgs
    exit $LASTEXITCODE
}
throw 'Python 3.11+ is required. Try the bundled Codex runtime or pass -Python with its executable path.'
