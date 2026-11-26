param([string]$Which)
$ErrorActionPreference = 'Stop'
$scripts = Get-Content /tmp/winps/scripts.json -Raw | ConvertFrom-Json -AsHashtable
$key = $scripts.Keys | Where-Object { $_ -like "*$Which*" } | Select-Object -First 1
$text = $scripts[$key]
# 1. parse check (real PowerShell parser) -------------------------------------------------
$errs = $null; $tokens = $null
[void][System.Management.Automation.Language.Parser]::ParseInput($text, [ref]$tokens, [ref]$errs)
if ($errs.Count) { $errs | ForEach-Object { Write-Output "PARSE ERROR: $($_.Message) @ line $($_.Extent.StartLineNumber)" }; exit 2 }
Write-Output "PARSE OK: $key"
