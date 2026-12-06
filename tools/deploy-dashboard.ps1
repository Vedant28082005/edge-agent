<#
.SYNOPSIS
  Builds the web dashboard and ships it to pi-brain, where the gateway serves ~/edge-agent/dashboard/dist (a bind mount).
  Neither tools\deploy.ps1 nor the images contain it.
.DESCRIPTION
  npm.cmd ci, npm.cmd run build, check dist, remove the old assets\ and index.html on the brain (the dist directory itself
  stays, so the container's mount stays valid), scp the new files, then check with curl.exe that the page served at -BaseUrl
  references the new index-*.js. No restart is needed. No root, no secrets. Host and user come from tools\nodes.psd1.
.PARAMETER BaseUrl
  The gateway as a browser reaches it, e.g. https://homebench.YOURTAILNET.ts.net
.PARAMETER VerifyOnly
  Build nothing and copy nothing: only check that -BaseUrl serves what is in dashboard\dist.
.PARAMETER DryRun
  Build and check dist, then print the ssh/scp/curl commands without running them.
.EXAMPLE
  .\tools\deploy-dashboard.ps1 -BaseUrl https://homebench.YOURTAILNET.ts.net
#>
param(
    [Parameter(Mandatory)][ValidatePattern('^https?://[^\s]+$')][string]$BaseUrl,
    [switch]$VerifyOnly,
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$app = Join-Path $root 'dashboard'
$dist = Join-Path $app 'dist'
$base = $BaseUrl.TrimEnd('/')

function Invoke-Native([string]$exe, [string[]]$arguments, [switch]$Always) {
    if ($DryRun -and -not $Always) { Write-Host "[dry-run] $exe $($arguments -join ' ')"; return }
    $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'      # PS 5.1 turns native stderr into errors
    & $exe @arguments
    $code = $LASTEXITCODE; $ErrorActionPreference = $prev
    if ($code -ne 0) { throw "$exe failed (exit $code)" }
}

if (-not $VerifyOnly) {
    Push-Location $app
    try {
        Invoke-Native 'npm.cmd' @('ci') -Always
        Invoke-Native 'npm.cmd' @('run', 'build') -Always
    } finally { Pop-Location }
}

# ---- the build: index.html, and every asset it references is there
$index = Join-Path $dist 'index.html'
if (-not (Test-Path $index)) { throw "no $index (build failed or never ran)" }
$html = Get-Content $index -Raw -Encoding UTF8
$refs = @([regex]::Matches($html, '(?:src|href)="/(assets/[^"]+)"') | ForEach-Object { $_.Groups[1].Value })
$js = @($refs | Where-Object { $_ -match '^assets/index-[A-Za-z0-9_-]+\.js$' })
if ($js.Count -ne 1) { throw "dist\index.html does not reference exactly one assets/index-*.js (found $($js.Count))" }
foreach ($r in $refs) {
    if (-not (Test-Path (Join-Path $dist $r))) { throw "dist\index.html references $r, which is not in dist" }
}
$js = $js[0]
Write-Host "Build: $js ($($refs.Count) referenced files present)"

function Test-Served {
    if ($DryRun) { Write-Host "[dry-run] curl.exe $base/  (must reference $js), then $base/$js"; return }
    $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $page = (& curl.exe -fsS --max-time 20 "$base/") -join "`n"
    $pageCode = $LASTEXITCODE
    if ($pageCode -eq 0) { & curl.exe -fsS --max-time 30 -o NUL "$base/$js" }
    $jsCode = $LASTEXITCODE
    $ErrorActionPreference = $prev
    if ($pageCode -ne 0) { throw "curl.exe could not read $base/ (exit $pageCode)" }
    if (-not $page.Contains($js)) {
        $old = [regex]::Match($page, 'assets/index-[A-Za-z0-9_-]+\.js').Value
        throw "the served page does not reference $js (it has: '$old')"
    }
    if ($jsCode -ne 0) { throw "$base/$js is referenced but not served (exit $jsCode)" }
    Write-Host "OK: $base/ serves $js"
}

if ($VerifyOnly) { Test-Served; return }

# ---- ship: upload to a staging folder, check it, then swap it in (the live dist is never emptied before the upload is whole)
. (Join-Path $PSScriptRoot 'deploy-lib.ps1')
$n = (Import-PowerShellDataFile (Join-Path $PSScriptRoot 'nodes.psd1'))['brain']
$dest = "$($n.User)@$($n.Host)"
if ("$($n.Dir)" -notmatch '^[~A-Za-z0-9_./-]*[A-Za-z0-9_-]$') { throw "tools\nodes.psd1: brain Dir '$($n.Dir)' is not usable" }
$dash = "$($n.Dir)/dashboard"
$remote = "$dash/dist"
$stage = "$dash/dist.staging"
$prev = "$dash/dist.prev"
$count = @(Get-ChildItem -LiteralPath $dist -Recurse -File).Count
Write-Host "Shipping $count files to ${dest}:$remote (staged in $stage, previous kept as $prev)"

# Docker creates a missing bind-mount source as a root-owned directory: say so instead of failing half way through.
try {
    Invoke-Ssh $dest "mkdir -p $remote && test -w $dash && test -w $remote && { test ! -e $remote/assets || test -w $remote/assets; }" -Why 'check that the dashboard folders are writable'
} catch {
    throw "$remote on the brain is not writable by $($n.User) (probably created by Docker), or ssh to $dest failed: $($_.Exception.Message) Once, for the first: ssh -t $dest 'sudo chown -R $($n.User): $dash'"
}
Invoke-Ssh $dest "rm -rf $stage && mkdir -p $stage" -Why 'empty the staging folder'
$items = @(Get-ChildItem -LiteralPath $dist | ForEach-Object { $_.Name })
try {
    Invoke-Scp -From $dist -Sources $items -Dest $dest -Target "$stage/" -Recurse
} catch {
    throw "Upload failed, so nothing was changed: the live dashboard is as it was. $($_.Exception.Message)"
}
Invoke-Ssh $dest "chmod -R a+rX $stage" -Why 'make the staged files readable'   # the gateway runs as another user and only reads
$out = @(Invoke-Ssh $dest (New-DashboardSwapCommand -Dist $remote -Stage $stage -Prev $prev -Count $count) -Capture -Why "verify $count staged files, then swap them in")
$out | ForEach-Object { Write-Host "    $_" }
if (-not $DryRun -and $out -notcontains 'SWAP-OK') { throw "the swap did not complete ($($out[-1])); see the lines above. $prev holds the previous dashboard." }
Test-Served
Write-Host "Done. The previous dashboard is in $prev on the brain. Reload the dashboard in the browser (Ctrl+F5)."
