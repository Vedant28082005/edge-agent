<#
.SYNOPSIS
  Tests tools\deploy-lib.ps1 and tools\check-runbooks.ps1 on this PC. Contacts no host and starts no service.
.DESCRIPTION
  - Invoke-Bounded: arguments reach the child intact, stdin is closed, a hung child is stopped at the limit (only that
    process), a failing child throws.
  - Invoke-Ssh / Invoke-Scp: against fake ssh and scp programs that log their command line: the safe options are present,
    the remote command arrives as one argument.
  - New-DashboardSwapCommand: run with sh on temporary folders: a good swap, a refused one (wrong file count: nothing
    changes), and a failing one (the previous dashboard is put back). Needs sh (Git for Windows).
  - check-runbooks.ps1: the real runbooks pass, a TAB or an escape character fails.
.EXAMPLE
  .\tools\deploy-lib-test.ps1
#>
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$script:fail = 0
function Check([string]$name, [bool]$ok, [string]$detail = '') {
    if ($ok) { Write-Host "  ok    $name" } else { Write-Host "  FAIL  $name $detail" -ForegroundColor Red; $script:fail++ }
}
$DryRun = $false
. (Join-Path $PSScriptRoot 'deploy-lib.ps1')

$work = Join-Path ([IO.Path]::GetTempPath()) ("deploy-lib-test-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $work | Out-Null
try {
    $py = Join-Path $root '.venv\Scripts\python.exe'
    if (-not (Test-Path $py)) { $py = (Get-Command python -CommandType Application | Select-Object -First 1).Source }

    Write-Host 'Invoke-Bounded'
    $tricky = @('plain', 'with space', 'say "hi"', 'back\slash', 'ends with backslash\', '', "semi;colon && amp", 'cd ~/x && { test -w a; }')
    $json = (Invoke-Bounded -Exe $py -Arguments (@('-c', 'import sys, json; print(json.dumps(sys.argv[1:]))') + $tricky) -Capture) -join ''
    $got = @(ConvertFrom-Json $json | ForEach-Object { $_ })
    Check 'arguments arrive unchanged' (($got -join '|') -eq ($tricky -join '|')) "got: $json"

    $sw = [Diagnostics.Stopwatch]::StartNew()
    $n = (Invoke-Bounded -Exe $py -Arguments @('-c', 'import sys; print(len(sys.stdin.read()))') -Capture -TimeoutSec 20) -join ''
    Check 'stdin is closed (a read ends at once)' ($n -eq '0' -and $sw.Elapsed.TotalSeconds -lt 15) "read $n bytes in $($sw.Elapsed.TotalSeconds) s"

    $before = @(Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($py)) -ErrorAction SilentlyContinue | ForEach-Object { $_.Id })
    $sw.Restart(); $msg = ''
    try { Invoke-Bounded -Exe $py -Arguments @('-c', 'import time; time.sleep(120)') -TimeoutSec 2 -What 'sleeper' } catch { $msg = $_.Exception.Message }
    Check 'a hung child is stopped at the limit and named' ($msg -like 'sleeper did not finish within 2 s*' -and $sw.Elapsed.TotalSeconds -lt 15) "msg: $msg"
    $pidInMsg = [regex]::Match($msg, 'pid (\d+)').Groups[1].Value
    Check 'the stopped process is gone' ($pidInMsg -ne '' -and -not (Get-Process -Id ([int]$pidInMsg) -ErrorAction SilentlyContinue))

    $msg = ''
    try { Invoke-Bounded -Exe $py -Arguments @('-c', 'import sys; sys.exit(3)') -What 'failer' } catch { $msg = $_.Exception.Message }
    Check 'a non-zero exit throws with the code' ($msg -eq 'failer failed (exit 3)') "msg: $msg"

    Write-Host 'Invoke-Ssh / Invoke-Scp (fake ssh and scp)'
    $bin = Join-Path $work 'bin'; New-Item -ItemType Directory $bin | Out-Null
    $log = Join-Path $work 'calls.log'
    foreach ($prog in 'ssh', 'scp') {
        Set-Content -LiteralPath (Join-Path $bin "$prog.cmd") -Encoding ASCII -Value "@echo off`r`necho $prog %* >>`"$log`"`r`nexit /b 0"
    }
    $oldPath = $env:PATH; $env:PATH = "$bin;$oldPath"
    try {
        $cmd = 'mkdir -p ~/edge-agent/panel && { test -w x; }'
        Invoke-Ssh 'u@h' $cmd -Why 'test call' | Out-Null
        Invoke-Scp -From $work -Sources @('one.txt', 'dir') -Dest 'u@h' -Target '~/edge-agent/x/' -Recurse
    } finally { $env:PATH = $oldPath }
    $lines = @(Get-Content -LiteralPath $log | ForEach-Object { $_.TrimEnd() })
    $sshLine = $lines | Where-Object { $_ -like 'ssh *' } | Select-Object -First 1
    $scpLine = $lines | Where-Object { $_ -like 'scp *' } | Select-Object -First 1
    Check 'ssh gets -n, BatchMode, ConnectTimeout, ServerAliveInterval' ($sshLine -like 'ssh -n -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=5 *') $sshLine
    Check 'the remote command is one quoted argument' ($sshLine -like '*u@h "mkdir -p ~/edge-agent/panel && { test -w x; }"') $sshLine
    Check 'scp keeps its progress meter (no -q), recursive, same options' ($scpLine -like 'scp -r -o BatchMode=yes*' -and $scpLine -notlike '* -q *') $scpLine
    Check 'scp sends relative names to host:path' ($scpLine -like '*one.txt dir u@h:~/edge-agent/x/') $scpLine

    Write-Host 'New-DashboardSwapCommand'
    $sh = Get-Command sh -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $sh) { Write-Warning 'sh not found: the swap command was NOT tested' }
    else {
        function New-Tree([string]$name, [hashtable]$files) {
            $dir = Join-Path $work $name
            foreach ($k in $files.Keys) {
                $f = Join-Path $dir $k; New-Item -ItemType Directory -Force (Split-Path $f) | Out-Null
                [IO.File]::WriteAllText($f, $files[$k])
            }
            return $dir
        }
        function Fwd([string]$p) { $p.Replace('\', '/') }
        function Run-Swap([string]$base, [int]$count) {
            $c = New-DashboardSwapCommand -Dist (Fwd "$base\dist") -Stage (Fwd "$base\dist.staging") -Prev (Fwd "$base\dist.prev") -Count $count
            $ErrorActionPreference = 'Continue'      # PS 5.1 turns native stderr into errors
            $out = @(& $sh.Source -c $c 2>&1 | ForEach-Object { "$_" })
            return @{ Out = $out; Code = $LASTEXITCODE }
        }
        $newFiles = @{ 'dist.staging\index.html' = 'NEW'; 'dist.staging\assets\index-new.js' = 'js2'; 'dist.staging\assets\style-new.css' = 'css2'; 'dist.staging\favicon.svg' = 'ico' }
        $oldFiles = @{ 'dist\index.html' = 'OLD'; 'dist\assets\index-old.js' = 'js1'; 'dist\assets\style-old.css' = 'css1' }

        # good swap
        $b = Join-Path $work 'good'
        New-Tree 'good' ($newFiles + $oldFiles) | Out-Null
        $r = Run-Swap $b 4
        Check 'good swap: reports SWAP-OK' ($r.Out -contains 'SWAP-OK' -and $r.Code -eq 0) ($r.Out -join ' / ')
        Check 'good swap: new index and assets are live' (([IO.File]::ReadAllText("$b\dist\index.html") -eq 'NEW') -and (Test-Path "$b\dist\assets\index-new.js") -and (Test-Path "$b\dist\favicon.svg"))
        Check 'good swap: old assets are gone from dist' (-not (Test-Path "$b\dist\assets\index-old.js") -and -not (Test-Path "$b\dist\assets\style-old.css"))
        Check 'good swap: dist.prev holds the previous dashboard' (([IO.File]::ReadAllText("$b\dist.prev\index.html") -eq 'OLD') -and (Test-Path "$b\dist.prev\assets\index-old.js"))
        Check 'good swap: staging is removed, no temp file is left' (-not (Test-Path "$b\dist.staging") -and -not (Test-Path "$b\dist\.index.html.new"))

        # a second deploy replaces dist.prev with the one before
        New-Tree 'good' @{ 'dist.staging\index.html' = 'NEWER'; 'dist.staging\assets\index-newer.js' = 'js3' } | Out-Null
        $r = Run-Swap $b 2
        Check 'second swap: dist.prev is now the first new one' ($r.Out -contains 'SWAP-OK' -and [IO.File]::ReadAllText("$b\dist.prev\index.html") -eq 'NEW' -and [IO.File]::ReadAllText("$b\dist\index.html") -eq 'NEWER')

        # wrong count (an interrupted upload): nothing changes
        $b = Join-Path $work 'short'
        New-Tree 'short' @{ 'dist.staging\index.html' = 'NEW'; 'dist.staging\assets\index-new.js' = 'js2'; 'dist\index.html' = 'OLD'; 'dist\assets\index-old.js' = 'js1' } | Out-Null
        $r = Run-Swap $b 3
        Check 'short upload: refused, exit 1' ($r.Code -eq 1 -and ($r.Out -join ' ') -like '*STAGING-MISMATCH-found-2-expected-3*') ($r.Out -join ' / ')
        Check 'short upload: the live dist is untouched, no dist.prev made' (([IO.File]::ReadAllText("$b\dist\index.html") -eq 'OLD') -and (Test-Path "$b\dist\assets\index-old.js") -and -not (Test-Path "$b\dist.prev"))

        # a failing step: the previous dashboard is put back
        $b = Join-Path $work 'broken'
        New-Tree 'broken' @{ 'dist.staging\index.html' = 'NEW'; 'dist.staging\assets\index-new.js' = 'js2'; 'dist\index.html' = 'OLD'; 'dist\assets' = 'a file where the folder should be' } | Out-Null
        $r = Run-Swap $b 2
        Check 'failed swap: says so and exits 1' ($r.Code -eq 1 -and ($r.Out -join ' ') -like '*SWAP-FAILED-PREVIOUS-RESTORED*') ($r.Out -join ' / ')
        Check 'failed swap: the old index is still live' ([IO.File]::ReadAllText("$b\dist\index.html") -eq 'OLD')
    }

    Write-Host 'check-runbooks.ps1'
    $check = Join-Path $PSScriptRoot 'check-runbooks.ps1'
    $ps = (Get-Command powershell.exe -CommandType Application).Source
    function Run-Check([string]$dir) {
        $ErrorActionPreference = 'Continue'
        $o = @(& $ps -NoProfile -ExecutionPolicy Bypass -File $check -Path $dir 2>&1 | ForEach-Object { "$_" })
        return @{ Out = $o; Code = $LASTEXITCODE }
    }
    $r = Run-Check (Join-Path $root 'deploy\runbooks')
    Check 'the real runbooks have no control characters' ($r.Code -eq 0) ($r.Out -join ' / ')
    $rb = Join-Path $work 'rb'; New-Item -ItemType Directory $rb | Out-Null
    $b92 = [string][char]92; $tab = [string][char]9; $esc = [string][char]27
    [IO.File]::WriteAllText("$rb\ok.md", "line one`nTest-Path dashboard${b92}src${b92}theme.ts`n")
    [IO.File]::WriteAllText("$rb\crlf.md", "a`r`nb`r`n")
    $r = Run-Check $rb
    Check 'clean files (LF and CRLF) pass' ($r.Code -eq 0) ($r.Out -join ' / ')
    [IO.File]::WriteAllText("$rb\tab.md", "x`nTest-Path dashboard${b92}src${tab}heme.ts`n")
    $r = Run-Check $rb
    Check 'a TAB fails and is located' ($r.Code -eq 1 -and ($r.Out -join ' ') -like '*tab.md:2:24: TAB*') ($r.Out -join ' / ')
    Remove-Item "$rb\tab.md"
    [IO.File]::WriteAllText("$rb\esc.md", "x${esc}[0m`n")
    $r = Run-Check $rb
    Check 'an escape character fails' ($r.Code -eq 1 -and ($r.Out -join ' ') -like '*esc.md:1:2: control*') ($r.Out -join ' / ')
} finally {
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
}
Write-Host ''
if ($script:fail -gt 0) { Write-Host "$($script:fail) check(s) FAILED" -ForegroundColor Red; exit 1 }
Write-Host 'deploy-lib and runbook checks passed' -ForegroundColor Green
