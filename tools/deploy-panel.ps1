<#
.SYNOPSIS
  Ships the touch panel bridge to pi-brain (staging directory ~/edge-agent/panel) and checks what arrived.
.DESCRIPTION
  Runs the bridge tests, copies the bridge, unit, udev rule and install scripts, and compares SHA-256 sums. It needs
  no root, carries no secret, and does not install, start or restart anything: those are the steps of
  deploy/runbooks/panel.md. Host and user come from the brain entry of tools\nodes.psd1.
.PARAMETER VerifyOnly
  Copy nothing: check that the installed bridge and unit match this checkout and that edge-panel is active.
.PARAMETER DryRun
  Run the local checks, then print the ssh/scp commands without running them.
.EXAMPLE
  .\tools\deploy-panel.ps1
#>
param(
    [switch]$VerifyOnly,
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$files = @(
    'tools\panel\panel_bridge.py', 'tools\panel\panel_ws.py', 'tools\panel\panel_admin.py',
    'tools\panel\system\install.sh', 'tools\panel\system\set-password.sh', 'tools\panel\system\install-udev.sh',
    'deploy\systemd\edge-panel.service', 'deploy\udev\99-edge-panel.rules'
) | ForEach-Object { Join-Path $root $_ }

. (Join-Path $PSScriptRoot 'deploy-lib.ps1')      # Invoke-Ssh / Invoke-Scp: no stdin, no prompts, time-limited, they say what they do

function Get-Sum([string]$path) { (Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLowerInvariant() }

# ---- local checks: files present, Linux line endings, tests
foreach ($f in $files) {
    if (-not (Test-Path -LiteralPath $f)) { throw "missing $f" }
    if ([IO.File]::ReadAllText($f).Contains("`r")) { throw "$f has Windows line endings; it must be LF" }
}
if (-not $VerifyOnly) {
    $python = Join-Path $root '.venv\Scripts\python.exe'
    if (Test-Path $python) {
        $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
        & $python -c 'import pytest, websockets'
        if ($LASTEXITCODE -ne 0) {
            $ErrorActionPreference = $prev
            throw 'test packages missing: .venv\Scripts\python.exe -m pip install -r tools\panel\requirements-dev.txt'
        }
        & $python -m pytest (Join-Path $root 'tools\panel\tests') -q -p no:cacheprovider
        $code = $LASTEXITCODE; $ErrorActionPreference = $prev
        if ($code -ne 0) { throw "the panel tests failed (exit $code)" }
    } else {
        Write-Warning "no .venv in ${root}: the panel tests were NOT run"
    }
}

$n = (Import-PowerShellDataFile (Join-Path $PSScriptRoot 'nodes.psd1'))['brain']
$dest = "$($n.User)@$($n.Host)"
if ("$($n.Dir)" -notmatch '^[~A-Za-z0-9_./-]*[A-Za-z0-9_-]$') { throw "tools\nodes.psd1: brain Dir '$($n.Dir)' is not usable" }
$stage = "$($n.Dir)/panel"

# compares the remote `sha256sum` lines with local files, by file name
function Test-Sums([string]$command, [string[]]$local, [string]$what) {
    if ($DryRun) { Write-Host "[dry-run] ssh $dest $command"; return @() }
    $out = @(Invoke-Ssh $dest $command -Capture -Why "compare SHA-256 sums ($what)")
    $remote = @{}
    foreach ($line in $out) {
        if ($line -match '^([0-9a-f]{64})\s+(\S+)$') { $remote[($Matches[2] -replace '^.*/', '')] = $Matches[1] }
    }
    foreach ($f in $local) {
        $name = Split-Path -Leaf $f
        if ($remote[$name] -ne (Get-Sum $f)) { throw "$what $name is missing or differs from this checkout" }
    }
    return $out
}

if ($VerifyOnly) {
    $installed = @($files | Where-Object { $_ -match '(panel_(bridge|ws|admin)\.py|edge-panel\.service)$' })
    $out = @(Test-Sums ('cd /usr/local/lib/edge-panel && sha256sum panel_bridge.py panel_ws.py panel_admin.py ' +
                        '/etc/systemd/system/edge-panel.service; ' +
                        'systemctl is-active edge-panel; true') $installed 'installed')
    if ($DryRun) { return }
    if ($out -notcontains 'active') { throw "edge-panel is not active (systemctl says '$($out[-1])')" }
    Write-Host 'OK: installed bridge and unit match this checkout, edge-panel is active.'
    return
}

Write-Host "Shipping $($files.Count) files to ${dest}:$stage"
Invoke-Ssh $dest "mkdir -p $stage" -Why 'create the staging folder'
Invoke-Scp -From $root -Sources @($files | ForEach-Object { $_.Substring($root.Length + 1).Replace('\', '/') }) -Dest $dest -Target "$stage/"
$names = ($files | ForEach-Object { Split-Path -Leaf $_ }) -join ' '
Test-Sums "cd $stage && sha256sum $names" $files 'staged' | Out-Null
if (-not $DryRun) { Write-Host "OK: $($files.Count) files staged. Nothing was installed or restarted (deploy/runbooks/panel.md)." }
