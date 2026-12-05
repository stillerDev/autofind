$ErrorActionPreference = 'Stop'

# Per-user install: no admin token and no machine-hive writes. The PATH edit lands in
# HKCU\Environment and the shortcuts/autostart entry use the current user.
$source = Split-Path -Parent $PSScriptRoot
$target = Join-Path $env:LOCALAPPDATA 'Programs\AutoFind'
# Build trees and toolchains are not part of the installed app: copying them
# used to add hundreds of MB (node_modules, shell-app/target, build).
$skip = @(
    '.git', 'dist', 'local-reports', 'packaging', '__pycache__',
    '.mypy_cache', '.pytest_cache', '.ruff_cache', '.demo-corpus',
    'build', 'node_modules', '.coverage', 'shell-debug-*.txt',
    'shell-relaunch-*.txt'
)

New-Item -ItemType Directory -Force -Path $target | Out-Null
$excludedDirs = @()
foreach ($name in $skip) { $excludedDirs += "/XD"; $excludedDirs += (Join-Path $source $name) }
foreach ($name in @('target', 'target-verify')) {
    $excludedDirs += "/XD"; $excludedDirs += (Join-Path $source (Join-Path 'shell-app' $name))
}
robocopy $source $target /E /NFL /NDL /NJH /NJS /NP @excludedDirs | Out-Null
if ($LASTEXITCODE -ge 8) { throw "robocopy failed with exit code $LASTEXITCODE" }

$answer = Read-Host 'Install Python dependencies into your user site-packages? [y/N]'
if ($answer -match '^(?i)y(es)?$') {
    python -m pip install --user -r (Join-Path $target 'requirements.txt')
} else {
    Write-Host 'Skipped dependency install; run: python -m pip install --user -r requirements.txt'
}

$bin = Join-Path $target 'bin'
New-Item -ItemType Directory -Force -Path $bin | Out-Null
# A .cmd on PATH runs in the caller's cwd; without pushd, Python cannot find
# the installed `core` package unless the user happens to cd into the install.
@(
    '@echo off',
    'pushd "%~dp0.."',
    'python -m core.cli %*',
    'set RC=%ERRORLEVEL%',
    'popd',
    'exit /b %RC%'
) | Set-Content -Encoding ascii (Join-Path $bin 'autofind.cmd')

Push-Location $target
try {
    python -m core.cli install
} finally {
    Pop-Location
}

$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (-not $userPath) { $userPath = '' }
if (($userPath -split ';') -notcontains $bin) {
    $separator = if ($userPath.EndsWith(';') -or -not $userPath) { '' } else { ';' }
    [Environment]::SetEnvironmentVariable('Path', "$userPath$separator$bin", 'User')
}

Write-Host "AutoFind installed for the current user at $target"
Write-Host 'Restart the shell to pick up the per-user PATH entry.'
