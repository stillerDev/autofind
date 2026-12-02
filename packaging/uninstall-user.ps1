$ErrorActionPreference = 'Continue'

# Per-user uninstall: no admin token and no machine-hive writes. Only the PATH value in
# HKCU\Environment and the install directory owned by this script are touched.
$target = Join-Path $env:LOCALAPPDATA 'Programs\AutoFind'

if (Test-Path $target) {
    Push-Location $target
    try {
        python -m core.cli uninstall --confirm
    } finally {
        Pop-Location
    }
}

$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if ($userPath) {
    $kept = @($userPath -split ';' | Where-Object {
        $_ -and ($_.TrimEnd('\') -ine (Join-Path $target 'bin').TrimEnd('\'))
    })
    [Environment]::SetEnvironmentVariable('Path', ($kept -join ';'), 'User')
}

if (Test-Path $target) {
    Remove-Item -Path $target -Recurse -Force
}

Write-Host 'AutoFind per-user install removed.'
Write-Host 'Restart the shell to refresh PATH.'
