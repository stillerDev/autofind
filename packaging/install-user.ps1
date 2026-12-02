$ErrorActionPreference = 'Stop'

# Per-user install: no admin token and no machine-hive writes. The PATH edit lands in
# HKCU\Environment and the shortcuts/autostart entry use the current user.
$source = Split-Path -Parent $PSScriptRoot
$target = Join-Path $env:LOCALAPPDATA 'Programs\AutoFind'
$skip = @('.git', 'dist', 'local-reports', 'packaging', '__pycache__')

New-Item -ItemType Directory -Force -Path $target | Out-Null
Get-ChildItem -Path $source -Force |
    Where-Object { $skip -notcontains $_.Name } |
    Copy-Item -Destination $target -Recurse -Force

python -m pip install --user -r (Join-Path $target 'requirements.txt')

$bin = Join-Path $target 'bin'
New-Item -ItemType Directory -Force -Path $bin | Out-Null
@('@echo off', 'python -m core.cli %*') | Set-Content -Encoding ascii (Join-Path $bin 'autofind.cmd')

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
