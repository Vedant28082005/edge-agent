<#
.SYNOPSIS
  Creates or replaces a scene from a small JSON file, lists scenes, or deletes one, through the gateway API (3.0.1).
.DESCRIPTION
  PowerShell 5.1 and curl.exe only. The password is typed at a hidden prompt. Password and token go to curl.exe on its
  standard input, never into arguments or files.

  Scene file: { "name": "Night", "actions": [ ACTION, ... ] }. Every ACTION has "capability" and "value" plus ONE of:
    "device": "<name or alias>"   (optionally with "room": "<room>")   looked up in GET /devices
    "endpoint_id": "ep_xxxxxxxx"
    "target": { "room": ..., "type": ..., "tag": ... }                 selector, resolved at each run

  A scene with the same name is replaced (PUT); otherwise a new one is created (POST).
  A member may only use its own rooms and may change or delete only scenes it created.
.EXAMPLE
  .\tools\scenes\make-scene.ps1 -BaseUrl $base -User $admin -File .\tools\scenes\examples\night.json
.EXAMPLE
  .\tools\scenes\make-scene.ps1 -BaseUrl $base -User $admin -List
.EXAMPLE
  .\tools\scenes\make-scene.ps1 -BaseUrl $base -User $admin -Delete Night
#>
[CmdletBinding(DefaultParameterSetName = 'Set')]
param(
    [Parameter(Mandatory)][ValidatePattern('^(https://[^\s"]+|http://(127\.0\.0\.1|localhost)(:\d+)?/?)$')][string]$BaseUrl,
    [Parameter(Mandatory)][string]$User,
    [Parameter(Mandatory, ParameterSetName = 'Set')][string]$File,
    [Parameter(Mandatory, ParameterSetName = 'List')][switch]$List,
    [Parameter(Mandatory, ParameterSetName = 'Delete')][string]$Delete,
    [Parameter(ParameterSetName = 'Set')][switch]$DryRun,      # log in, resolve names and print the body; write nothing
    [securestring]$Password
)
$ErrorActionPreference = 'Stop'
$base = $BaseUrl.TrimEnd('/')
$consoleEncoding = [Console]::OutputEncoding
$pipeEncoding = $global:OutputEncoding
$script:token = $null

function Format-CurlString([string]$s) { '"' + $s.Replace('\', '\\').Replace('"', '\"') + '"' }

function Invoke-Api([string]$method, [string]$path, $body) {
    $cfg = @("url = $(Format-CurlString "$base$path")", "request = $(Format-CurlString $method)", 'write-out = "\n%{http_code}"')
    if ($script:token) { $cfg += "header = $(Format-CurlString "Authorization: Bearer $($script:token)")" }
    if ($null -ne $body) {
        $json = ConvertTo-Json -InputObject $body -Depth 8 -Compress
        $cfg += 'header = "Content-Type: application/json"', "data-raw = $(Format-CurlString $json)"
    }
    $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'      # PS 5.1 turns native stderr into errors
    $out = @(($cfg -join "`n") | & curl.exe -sS --max-time 20 -K -)
    $code = $LASTEXITCODE; $ErrorActionPreference = $prev
    if ($code -ne 0 -or $out.Count -lt 1) { throw "curl.exe could not reach $base$path (exit $code)" }
    $status = [int]$out[-1]
    $text = ''
    if ($out.Count -gt 1) { $text = ($out[0..($out.Count - 2)] -join "`n").Trim() }
    $data = $null
    if ($text) { try { $data = $text | ConvertFrom-Json } catch { $data = $null } }
    if ($status -ge 300) {
        $why = ''
        if ($data -and $data.error) { $why = " $($data.error): $($data.message)" }
        throw "$method $path failed: HTTP $status$why"
    }
    return $data
}

# a JSON array arrives as one pipeline object in PS 5.1: unroll it
function Get-ApiList([string]$path) { $r = Invoke-Api 'GET' $path $null; foreach ($x in $r) { if ($null -ne $x) { $x } } }

function Format-Target($t) { (@($t.PSObject.Properties | ForEach-Object { "$($_.Name)=$($_.Value)" }) -join ' ') }

function Resolve-Action($a, [object[]]$devices, [int]$n) {
    $names = @($a.PSObject.Properties.Name)
    $extra = @($names | Where-Object { $_ -notin 'device', 'room', 'endpoint_id', 'target', 'capability', 'value' })
    if ($extra) { throw "action ${n}: unknown field(s) $($extra -join ', ')" }
    if ('capability' -notin $names -or 'value' -notin $names) { throw "action ${n}: needs capability and value" }
    if (@($names | Where-Object { $_ -in 'device', 'endpoint_id', 'target' }).Count -ne 1) {
        throw "action ${n}: give exactly one of device, endpoint_id, target"
    }
    if ($a.target) { $target = $a.target }
    elseif ($a.endpoint_id) { $target = @{ endpoint_id = $a.endpoint_id } }
    else {
        $hits = @($devices | Where-Object { ($_.name -eq $a.device -or @($_.aliases) -contains $a.device) -and
                                           (-not $a.room -or $_.room -eq $a.room) })
        if ($hits.Count -ne 1) {
            $have = ($devices | ForEach-Object { "'$($_.name)' ($($_.room))" }) -join ', '
            throw "action ${n}: $($hits.Count) devices match '$($a.device)'. Visible to '$User': $have"
        }
        if ($hits[0].risk -eq 'confirm') {
            Write-Warning "'$($hits[0].name)' is risk:confirm: every run of this scene will need approval, and the panel cannot give it."
        }
        $target = @{ endpoint_id = $hits[0].endpoint_id }
    }
    return [ordered]@{ target = $target; capability = $a.capability; value = $a.value }
}

try {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    $global:OutputEncoding = New-Object System.Text.UTF8Encoding($false)   # what is piped to curl.exe

    if ($PSCmdlet.ParameterSetName -eq 'Set') {          # read the file before asking for a password
        $spec = Get-Content -LiteralPath $File -Raw -Encoding UTF8 | ConvertFrom-Json
        if (-not $spec.name -or -not $spec.actions) { throw "$File needs `"name`" and `"actions`"" }
    }

    if (-not $Password) { $Password = Read-Host "Password for $User" -AsSecureString }
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Password)
    try {
        $login = Invoke-Api 'POST' '/auth/login' @{ username = $User; password = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    $script:token = $login.access_token

    if ($List) {
        $scenes = @(Get-ApiList '/scenes')
        if (-not $scenes) { Write-Host 'no scenes'; return }
        foreach ($s in $scenes) {
            $broken = ''
            if ($s.broken) { $broken = ' BROKEN' }
            Write-Host "$($s.scene_id)  $($s.name)$broken"
            foreach ($a in $s.actions) { Write-Host "    $(Format-Target $a.target)  $($a.capability) = $($a.value)" }
        }
        return
    }

    if ($Delete) {
        $match = @(Get-ApiList '/scenes' | Where-Object { $_.name -ceq $Delete })
        if ($match.Count -ne 1) { throw "no scene named '$Delete' (names are case-sensitive here; see -List)" }
        Invoke-Api 'DELETE' "/scenes/$($match[0].scene_id)" $null | Out-Null
        Write-Host "deleted '$Delete' ($($match[0].scene_id))"
        return
    }

    $devices = @(Get-ApiList '/devices')
    $actions = @()
    $n = 0
    foreach ($a in $spec.actions) { $n++; $actions += Resolve-Action $a $devices $n }
    $body = [ordered]@{ name = $spec.name; actions = @($actions) }
    $match = @(Get-ApiList '/scenes' | Where-Object { $_.name -ceq $spec.name })
    if ($DryRun) {
        $verb = 'POST /scenes'
        if ($match.Count -eq 1) { $verb = "PUT /scenes/$($match[0].scene_id)" }
        Write-Host "[dry-run] $verb"
        Write-Host (ConvertTo-Json -InputObject $body -Depth 8)
        return
    }
    if ($match.Count -eq 1) {
        $r = Invoke-Api 'PUT' "/scenes/$($match[0].scene_id)" $body
        Write-Host "replaced '$($r.name)' ($($r.scene_id)), $($actions.Count) actions"
    } else {
        $r = Invoke-Api 'POST' '/scenes' $body
        Write-Host "created '$($r.name)' ($($r.scene_id)), $($actions.Count) actions"
    }
} finally {
    $script:token = $null
    [Console]::OutputEncoding = $consoleEncoding
    $global:OutputEncoding = $pipeEncoding
}
