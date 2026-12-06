<#
.SYNOPSIS
  Fails if a runbook (deploy/runbooks/*.md) contains a control character.
.DESCRIPTION
  A runbook is copied into PowerShell command by command. A tab, a form feed or a stray escape (for example from "\t" or
  "\f" in "dashboard\src\theme.ts" being read as an escape sequence when the file was written) changes the command without
  showing. Only line feeds (and the carriage return of a CRLF line end) are allowed. The check reads bytes, so it also
  catches a NUL. It prints file:line:column and the character's code, and exits 1.
.PARAMETER Path
  The folder to check. Default: deploy\runbooks next to tools\.
.EXAMPLE
  .\tools\check-runbooks.ps1
#>
param([string]$Path)
$ErrorActionPreference = 'Stop'
if (-not $Path) { $Path = Join-Path (Split-Path -Parent $PSScriptRoot) 'deploy\runbooks' }
$files = @(Get-ChildItem -LiteralPath $Path -Filter '*.md' -File)
if ($files.Count -eq 0) { throw "no runbooks found in $Path" }

$bad = 0
foreach ($f in $files) {
    $bytes = [IO.File]::ReadAllBytes($f.FullName)
    $line = 1; $col = 1
    for ($i = 0; $i -lt $bytes.Length; $i++) {
        $b = $bytes[$i]
        if ($b -eq 10) { $line++; $col = 1; continue }
        $isCr = ($b -eq 13 -and $i + 1 -lt $bytes.Length -and $bytes[$i + 1] -eq 10)
        if (($b -lt 32 -or $b -eq 127) -and -not $isCr) {
            $bad++
            $name = if ($b -eq 9) { 'TAB' } elseif ($b -eq 13) { 'lone CR' } else { 'control' }
            Write-Host ("{0}:{1}:{2}: {3} character (0x{4:X2})" -f $f.Name, $line, $col, $name, $b) -ForegroundColor Red
        }
        $col++
    }
}
if ($bad -gt 0) { Write-Host "$bad control character(s) in the runbooks (a TAB usually means a backslash-t in a path)" -ForegroundColor Red; exit 1 }
Write-Host "OK: $($files.Count) runbooks, no control characters"
