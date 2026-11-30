# Syntrix versioned backup - Windows restore (runs ON the target over WinRM).
# Usage: restore_windows.ps1 <params.json>
# params: restore_id, archive, restore_files, restore_system_settings, skip_paths [..]
# 1. extracts the zip, 2. writes a PRE-RESTORE CHECKPOINT (files that will be overwritten
# + a firewall export) to C:\ProgramData\Syntrix\backups\pre_restore_<id>.zip,
# 3. copies files back (%USERPROFILE% remapped to this PC's profile), 4. imports firewall
# rules, merges environment variables, 5. prints SYNTRIX_RESTORE={json}.
param([Parameter(Mandatory = $true)][string]$ParamsPath)
$ErrorActionPreference = 'Stop'
$p = Get-Content -Raw -Path $ParamsPath | ConvertFrom-Json
$rid = $p.restore_id
$stage = Join-Path $env:TEMP "syntrix_restore_$rid"
if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
Expand-Archive -LiteralPath $p.archive -DestinationPath $stage -Force
$doc = Get-Content -Raw -Path (Join-Path $stage 'manifest.json') | ConvertFrom-Json
if ($doc.meta.os_family -ne 'windows') { throw 'archive is not a Windows snapshot' }

$skip = @($p.skip_paths)
$plan = New-Object System.Collections.ArrayList
$skipped = 0
foreach ($prop in $doc.files.PSObject.Properties) {
    $e = $prop.Value
    $isSys = $e.category -eq 'system_setting'
    if (($isSys -and -not $p.restore_system_settings) -or ((-not $isSys) -and -not $p.restore_files)) { continue }
    if ($e.export) { if ($isSys) { [void]$plan.Add(@{ arc = $prop.Name; e = $e; dest = $null }) }; continue }
    $dest = [Environment]::ExpandEnvironmentVariables([string]$e.dest)
    $blocked = $false
    foreach ($s in $skip) { if ($s -and $dest -like "$s*") { $blocked = $true } }
    if ($blocked) { $skipped++; continue }
    [void]$plan.Add(@{ arc = $prop.Name; e = $e; dest = $dest })
}

# ---- safety checkpoint ------------------------------------------------------
$ckRoot = 'C:\ProgramData\Syntrix\backups'
$ckTree = Join-Path $ckRoot "pre_restore_$rid"
New-Item -ItemType Directory -Force -Path $ckTree | Out-Null
$kept = 0
foreach ($item in $plan) {
    if ($item.dest -and (Test-Path -LiteralPath $item.dest -PathType Leaf)) {
        $rel = $item.dest.Substring(0, 1) + '\' + $item.dest.Substring(3)
        $t = Join-Path $ckTree $rel
        New-Item -ItemType Directory -Force -Path (Split-Path $t) | Out-Null
        Copy-Item -LiteralPath $item.dest -Destination $t -Force
        $kept++
    }
}
if ($p.restore_system_settings) { & netsh advfirewall export (Join-Path $ckTree 'firewall.wfw') | Out-Null }
$ck = "$ckTree.zip"
Compress-Archive -Path (Join-Path $ckTree '*') -DestinationPath $ck -Force
Remove-Item $ckTree -Recurse -Force
Write-Output "CHECKPOINT $ck ($kept existing file(s) saved)"

# ---- apply -----------------------------------------------------------------
$nFiles = 0; $nSys = 0
$denyEnv = 'PATH', 'PATHEXT', 'COMSPEC', 'WINDIR', 'SYSTEMROOT', 'TEMP', 'TMP', 'USERNAME', 'USERPROFILE', 'COMPUTERNAME',
    'PROCESSOR_ARCHITECTURE', 'PROCESSOR_IDENTIFIER', 'PROCESSOR_LEVEL', 'PROCESSOR_REVISION', 'NUMBER_OF_PROCESSORS', 'OS',
    'PSMODULEPATH', 'DRIVERDATA', 'USERDOMAIN', 'USERDOMAIN_ROAMINGPROFILE', 'ONEDRIVE', 'HOMEDRIVE', 'HOMEPATH'
foreach ($item in $plan) {
    $e = $item.e
    $src = Join-Path $stage ($item.arc -replace '/', '\')
    if ($e.export) {
        switch ($e.kind) {
            'firewall' {
                & netsh advfirewall import $src | Out-Null
                Write-Output 'RELOAD Windows Firewall rules imported'; $nSys++
            }
            'env_vars' {
                $vars = Get-Content -Raw -LiteralPath $src | ConvertFrom-Json
                foreach ($scope in 'Machine', 'User') {
                    foreach ($v in $vars.$scope.PSObject.Properties) {
                        if ($denyEnv -contains $v.Name.ToUpper()) {
                            if ($v.Name -ieq 'Path') {      # merge, never replace: append entries this PC lacks
                                $cur = [Environment]::GetEnvironmentVariable('Path', $scope)
                                $have = @($cur -split ';' | Where-Object { $_ })
                                $add = @($v.Value -split ';' | Where-Object { $_ -and ($have -notcontains $_) -and (Test-Path -LiteralPath ([Environment]::ExpandEnvironmentVariables($_))) })
                                if ($add.Count) { [Environment]::SetEnvironmentVariable('Path', (($have + $add) -join ';'), $scope) }
                            }
                            continue
                        }
                        [Environment]::SetEnvironmentVariable($v.Name, [string]$v.Value, $scope); $nSys++
                    }
                }
                Write-Output 'RELOAD environment variables merged (Path entries appended, system variables untouched)'
            }
            default { }   # software / task / winget lists are informational
        }
        continue
    }
    if (-not (Test-Path -LiteralPath $src)) { continue }
    New-Item -ItemType Directory -Force -Path (Split-Path $item.dest) | Out-Null
    Copy-Item -LiteralPath $src -Destination $item.dest -Force
    if ($e.category -eq 'system_setting') { $nSys++ } else { $nFiles++ }
}
Remove-Item $stage -Recurse -Force
$r = [ordered]@{ files = $nFiles; system = $nSys; skipped = $skipped; checkpoint = $ck }
Write-Output ('SYNTRIX_RESTORE=' + ($r | ConvertTo-Json -Compress))
