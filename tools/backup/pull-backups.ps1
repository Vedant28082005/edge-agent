<#
.SYNOPSIS
  Copies the newest brain backups to this PC. Run by hand, when you decide to.
.DESCRIPTION
  A backup holds the three databases (users, rules, chat memory, device registry), the config files, the Mosquitto
  certificates INCLUDING server.key, and the dynamic-security state, which holds the HASHED PASSWORDS of every node.
  Treat the files like secrets: keep them off shared or synced folders. They hold none of /etc/edge-agent/secrets.

  Steps: ssh (asks the brain's sudo password) copies the newest -Count archives into ~/edge-backup-export on the brain,
  scp brings them here, the SHA-256 of each is checked, then the export folder's copies on the brain are removed.
  Nothing on the brain's backup directory changes.
.PARAMETER Target
  ssh destination of the brain.
.PARAMETER OutDir
  Folder on this PC. Default: edge-backups in the repository, which git ignores (tools\secret_scan.py also refuses
  these files). A folder inside the repository that git does not ignore is refused.
.PARAMETER Count
  How many of the newest backups (1-7).
.PARAMETER DryRun
  Print the ssh and scp commands without running them.
.EXAMPLE
  .\tools\backup\pull-backups.ps1 -Target homebench@100.82.120.100
#>
param(
    [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+$')][string]$Target,
    [string]$OutDir,
    [ValidateRange(1, 7)][int]$Count = 1,
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if (-not $OutDir) { $OutDir = Join-Path $repo 'edge-backups' }
$full = [System.IO.Path]::GetFullPath($OutDir)
if ($full -eq $repo -or $full.StartsWith($repo + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
    # 'x' matches no file pattern, so this asks whether the FOLDER is ignored
    $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    & git -C $repo check-ignore -q -- (Join-Path $full 'x')
    $code = $LASTEXITCODE; $ErrorActionPreference = $prev
    if ($code -ne 0) { throw 'OutDir is inside the repository and git does not ignore it' }
}

function Invoke-Native([string]$exe, [string[]]$arguments) {
    if ($DryRun) { Write-Host "[dry-run] $exe $($arguments -join ' ')"; return @() }
    $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'      # PS 5.1 turns native stderr into errors
    $out = & $exe @arguments
    $code = $LASTEXITCODE; $ErrorActionPreference = $prev
    if ($code -ne 0) { throw "$exe failed (exit $code)" }
    return $out
}

$export = 'edge-backup-export'          # in the home directory on the brain
$user = $Target.Split('@')[0]
if (-not $DryRun) {
    New-Item -ItemType Directory -Force $full | Out-Null
    # only this Windows account may read the folder
    Invoke-Native 'icacls.exe' @($full, '/inheritance:r', '/grant:r', "$($env:USERDOMAIN)\$($env:USERNAME):(OI)(CI)F") | Out-Null
}

# -t: sudo asks for its password on this console
$remote = "sudo python3 -I /usr/local/lib/edge-ops/edge_backup.py export --to /home/$user/$export --owner $user --count $Count"
if ($DryRun) { Write-Host "[dry-run] ssh -t $Target '$remote'" }
else {
    $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    & ssh -t $Target $remote
    $code = $LASTEXITCODE; $ErrorActionPreference = $prev
    if ($code -ne 0) { throw "the export on the brain failed (exit $code)" }
}

try {
    Invoke-Native 'scp' @('-q', '-p', "${Target}:$export/edge-*", $full) | Out-Null
    if (-not $DryRun) {
        $sums = @(Get-ChildItem -LiteralPath $full -Filter 'edge-*.tar.gz.sha256')
        if ($sums.Count -eq 0) { throw 'nothing was copied' }
        foreach ($s in $sums) {
            $archive = $s.FullName.Substring(0, $s.FullName.Length - '.sha256'.Length)
            $want = ((Get-Content -LiteralPath $s.FullName -TotalCount 1) -split '\s+')[0]
            $got = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash
            if ($got -ne $want) { throw "checksum mismatch: $archive" }
            Write-Host "OK $archive"
        }
    }
} finally {
    Invoke-Native 'ssh' @($Target, "rm -f -- $export/edge-*.tar.gz $export/edge-*.tar.gz.sha256") | Out-Null
}
Write-Host "Backups are in $full"
Write-Warning 'This copy holds the broker private key and hashed node credentials: keep it private.'
