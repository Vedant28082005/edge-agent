# Shared by deploy-dashboard.ps1 and deploy-panel.ps1 (dot-sourced; reads the caller's $DryRun).
#
# Why not `& ssh ...`: the child inherits this window's stdin (a stray read, or a prompt nobody sees, blocks forever),
# and nothing bounds the call. Here every ssh/scp call
#   - gets stdin closed at once (what `ssh -n` does; scp never needs it),
#   - runs with BatchMode (no password or host-key prompt: it fails with a message instead of waiting), ConnectTimeout and
#     ServerAlive probes, so a dead link ends in seconds,
#   - has a wall-clock limit; on expiry only that one process (started here) is stopped, and the script says which call,
#   - prints what it is about to do, and scp keeps its progress meter (no -q).
# No secret passes through any of these calls (host, user and paths come from tools\nodes.psd1).

$script:SshOptions = @('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=3')

# One argument as CommandLineToArgvW wants it (ssh.exe and scp.exe parse their command line that way).
function ConvertTo-WinArg([string]$Arg) {
    if ($Arg -eq '') { return '""' }
    if ($Arg -notmatch '[\s"]') { return $Arg }
    $s = [regex]::Replace($Arg, '(\\*)"', '$1$1\"')       # backslashes before a quote are doubled, the quote escaped
    $s = [regex]::Replace($s, '(\\+)$', '$1$1')           # and so are trailing ones, before the closing quote
    return '"' + $s + '"'
}

# Runs `$Exe @Arguments` with stdin closed and a time limit. Output goes to this console; with -Capture the stdout lines are
# returned instead (stderr always goes to the console). Throws on a non-zero exit or on timeout.
function Invoke-Bounded {
    param(
        [Parameter(Mandatory)][string]$Exe,
        [string[]]$Arguments = @(),
        [int]$TimeoutSec = 120,
        [string]$WorkingDirectory,
        [switch]$Capture,
        [string]$What = $Exe
    )
    $cmd = Get-Command $Exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cmd) { throw "$What : '$Exe' was not found on PATH" }
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $cmd.Source
    $psi.Arguments = (@($Arguments | ForEach-Object { ConvertTo-WinArg $_ })) -join ' '
    $psi.UseShellExecute = $false
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = [bool]$Capture
    if ($WorkingDirectory) { $psi.WorkingDirectory = $WorkingDirectory }
    $p = [System.Diagnostics.Process]::Start($psi)
    try {
        $p.StandardInput.Close()
        $outTask = if ($Capture) { $p.StandardOutput.ReadToEndAsync() } else { $null }
        if (-not $p.WaitForExit($TimeoutSec * 1000)) {
            try { $p.Kill() } catch { }
            throw "$What did not finish within $TimeoutSec s and was stopped (pid $($p.Id)). Nothing after it ran."
        }
        $p.WaitForExit()                                  # let redirected output drain
        if ($p.ExitCode -ne 0) { throw "$What failed (exit $($p.ExitCode))" }
        if ($outTask) { return @($outTask.Result -split "`r?`n" | Where-Object { $_ -ne '' }) }
    } finally { $p.Dispose() }
}

function Invoke-Ssh {
    param([Parameter(Mandatory)][string]$Dest, [Parameter(Mandatory)][string]$Command, [int]$TimeoutSec = 60, [switch]$Capture, [string]$Why = '')
    Write-Host ("  ssh {0}: {1}" -f $Dest, $(if ($Why) { $Why } else { $Command }))
    if ($DryRun) { Write-Host "[dry-run] ssh -n $Dest $Command"; return @() }
    Invoke-Bounded -Exe 'ssh' -Arguments (@('-n') + $script:SshOptions + @($Dest, $Command)) -TimeoutSec $TimeoutSec -Capture:$Capture -What "ssh $Dest ($(if ($Why) { $Why } else { $Command }))"
}

# $Sources are relative to $From, so no drive letter (scp reads "C:" as a host name).
function Invoke-Scp {
    param([Parameter(Mandatory)][string]$From, [Parameter(Mandatory)][string[]]$Sources, [Parameter(Mandatory)][string]$Dest,
          [Parameter(Mandatory)][string]$Target, [switch]$Recurse, [int]$TimeoutSec = 600)
    Write-Host ("  scp {0} item(s) from {1} -> {2}:{3}" -f $Sources.Count, $From, $Dest, $Target)
    $scpArgs = @()
    if ($Recurse) { $scpArgs += '-r' }
    $scpArgs += $script:SshOptions
    $scpArgs += $Sources
    $scpArgs += "${Dest}:$Target"
    if ($DryRun) { Write-Host "[dry-run] scp $($scpArgs -join ' ')"; return }
    Invoke-Bounded -Exe 'scp' -Arguments $scpArgs -WorkingDirectory $From -TimeoutSec $TimeoutSec -What "scp to ${Dest}:$Target"
}

# The remote half of the dashboard swap, as one POSIX sh command line (no quotes in it, so it survives ssh as one argument).
#   - the staged file count must equal the local one, and index.html must be there, or nothing is touched;
#   - the live dist is copied to dist.prev (replacing the previous dist.prev) before anything changes;
#   - new assets go in beside the old ones (their names carry a content hash), index.html is replaced by a rename, then
#     the assets no longer referenced are removed. dist itself is never renamed or removed: the container's bind mount
#     keeps pointing at it, so there is no restart and no moment with an empty page;
#   - if any step fails the old content is put back from dist.prev.
function New-DashboardSwapCommand {
    param([Parameter(Mandatory)][string]$Dist, [Parameter(Mandatory)][string]$Stage, [Parameter(Mandatory)][string]$Prev, [Parameter(Mandatory)][int]$Count)
    $d, $s, $p = $Dist, $Stage, $Prev
    $parts = @(
        "n=`$(find $s -type f | wc -l)",
        "if [ `$n -ne $Count ] || [ ! -s $s/index.html ]; then echo STAGING-MISMATCH-found-`$n-expected-$Count; exit 1; fi",
        "rm -rf $p && mkdir -p $p && cp -a $d/. $p/ || { echo PREVIOUS-COPY-FAILED; exit 1; }",
        "r() { rm -rf $d/assets $d/index.html $d/.index.html.new; cp -a $p/. $d/; echo SWAP-FAILED-PREVIOUS-RESTORED; exit 1; }",
        "mkdir -p $d/assets || r",
        "cp -a $s/assets/. $d/assets/ || r",
        "for f in $s/*; do b=`${f##*/}; [ `$b = assets ] || [ `$b = index.html ] || cp -a `$f $d/ || r; done",
        "cp $s/index.html $d/.index.html.new || r",
        "mv -f $d/.index.html.new $d/index.html || r",
        "for f in $d/assets/*; do [ -e $s/assets/`${f##*/} ] || rm -f `$f || r; done",
        "rm -rf $s",
        "echo SWAP-OK"
    )
    return ($parts -join '; ')
}
