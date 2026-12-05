<#
.SYNOPSIS
  Switches one device to the opposite of its current power, then prints what GET /devices says about it every 500 ms.
.DESCRIPTION
  Diagnostic for the touch panel. It really switches the device. With -Toggles N it only switches it N times, one
  every 2 s: the bridge then logs the event-to-redraw latency (deploy/runbooks/panel-v2.md). An even N leaves the
  device as it was. PowerShell 5.1 and curl.exe only. The password is typed
  at a hidden prompt; password and token go to curl.exe on its standard input, never into arguments or files.
  Nothing secret is printed.
.EXAMPLE
  .\tools\panel\probe_set.ps1 -BaseUrl https://homebench.YOURTAILNET.ts.net
#>
param(
    [Parameter(Mandatory)][ValidatePattern('^(https://[^\s"]+|http://(127\.0\.0\.1|localhost)(:\d+)?/?)$')][string]$BaseUrl,
    [string]$User = 'panel',
    [string]$Device = 'Fan',
    [ValidateRange(1, 120)][int]$Seconds = 15,
    [ValidateRange(0, 100)][int]$Toggles = 0,
    [securestring]$Password
)
$ErrorActionPreference = 'Stop'
$base = $BaseUrl.TrimEnd('/')
$consoleEncoding = [Console]::OutputEncoding
$pipeEncoding = $global:OutputEncoding
$script:token = $null

function Format-CurlString([string]$s) { '"' + $s.Replace('\', '\\').Replace('"', '\"') + '"' }

# -> @{ Status; Data }. Does not throw on an HTTP error: a refused set is an answer worth printing.
function Invoke-Api([string]$method, [string]$path, $body) {
    $cfg = @("url = $(Format-CurlString "$base$path")", "request = $(Format-CurlString $method)", 'write-out = "\n%{http_code}"')
    if ($script:token) { $cfg += "header = $(Format-CurlString "Authorization: Bearer $($script:token)")" }
    if ($null -ne $body) {
        $json = ConvertTo-Json -InputObject $body -Depth 5 -Compress
        $cfg += 'header = "Content-Type: application/json"', "data-raw = $(Format-CurlString $json)"
    }
    $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'      # PS 5.1 turns native stderr into errors
    $out = @(($cfg -join "`n") | & curl.exe -sS --max-time 10 -K -)
    $code = $LASTEXITCODE; $ErrorActionPreference = $prev
    if ($code -ne 0 -or $out.Count -lt 1) { return @{ Status = 0; Data = $null } }
    $text = ''
    if ($out.Count -gt 1) { $text = ($out[0..($out.Count - 2)] -join "`n").Trim() }
    $data = $null
    if ($text) { try { $data = $text | ConvertFrom-Json } catch { $data = $null } }
    return @{ Status = [int]$out[-1]; Data = $data }
}

# a JSON array arrives as one pipeline object in PS 5.1: loop over it
function Find-Device {
    $r = Invoke-Api 'GET' '/devices' $null
    if ($r.Status -ne 200) { return @{ Status = $r.Status; Item = $null } }
    $hit = $null
    foreach ($d in $r.Data) { if ($d.name -eq $Device) { $hit = $d } }
    return @{ Status = 200; Item = $hit }
}

function Format-State($found) {
    if ($found.Status -ne 200) { return "HTTP $($found.Status)" }
    if (-not $found.Item) { return 'device not in the list' }
    $d = $found.Item
    $power = 'ABSENT'
    if ($d.state -and (@($d.state.PSObject.Properties.Name) -contains 'power')) {
        if ($null -eq $d.state.power) { $power = 'null' } else { $power = "$($d.state.power)" }
    }
    return "online=$($d.online) present=$($d.present) power=$power"
}

try {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    $global:OutputEncoding = New-Object System.Text.UTF8Encoding($false)   # what is piped to curl.exe

    if (-not $Password) { $Password = Read-Host "Password for $User" -AsSecureString }
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Password)
    try {
        $login = Invoke-Api 'POST' '/auth/login' @{ username = $User; password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    if ($login.Status -ne 200) { throw "login failed: HTTP $($login.Status)" }
    $script:token = $login.Data.access_token

    $before = Find-Device
    if (-not $before.Item) { throw "no device named '$Device' ($(Format-State $before))" }
    Write-Host "before     $(Format-State $before)"
    if ($null -eq $before.Item.state.power) { throw "'$Device' reports no power value: nothing to switch to" }
    $want = -not [bool]$before.Item.state.power

    if ($Toggles -gt 0) {
        for ($i = 1; $i -le $Toggles; $i++) {
            $set = Invoke-Api 'POST' "/devices/$($before.Item.endpoint_id)/set" @{ capability = 'power'; value = $want }
            Write-Host "$i/$Toggles power=$want -> HTTP $($set.Status) ok=$($set.Data.ok)"
            if ($set.Status -ne 200) { throw 'a set failed; stopping' }
            $want = -not $want
            Start-Sleep -Seconds 2
        }
        return
    }

    $watch = [Diagnostics.Stopwatch]::StartNew()
    $set = Invoke-Api 'POST' "/devices/$($before.Item.endpoint_id)/set" @{ capability = 'power'; value = $want }
    Write-Host ("set power={0}  -> HTTP {1} ok={2} status={3} verified={4} error={5}  after {6:n2} s" -f `
        $want, $set.Status, $set.Data.ok, $set.Data.status, $set.Data.verified, $set.Data.error, $watch.Elapsed.TotalSeconds)

    $watch.Restart()
    $next = 0
    while ($watch.Elapsed.TotalSeconds -lt $Seconds) {
        $found = Find-Device
        Write-Host ("t={0,5:n1} s  {1}" -f $watch.Elapsed.TotalSeconds, (Format-State $found))
        $next += 500
        $wait = $next - $watch.ElapsedMilliseconds
        if ($wait -gt 0) { Start-Sleep -Milliseconds $wait }
    }
} finally {
    $script:token = $null
    [Console]::OutputEncoding = $consoleEncoding
    $global:OutputEncoding = $pipeEncoding
}
