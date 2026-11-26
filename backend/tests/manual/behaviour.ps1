$ErrorActionPreference = 'Stop'
$scripts = Get-Content /tmp/winps/scripts.json -Raw | ConvertFrom-Json -AsHashtable
$S = @{}; foreach ($k in $scripts.Keys) { $S[($k -replace '^.*::','')] = $scripts[$k] }
$inst = $S['[4/6] Run installer']; $folder = $S['[1/2] Verify every folder file checksum']; $detect = $S['[1/2] Detect installed application / hotfix']
$env:SystemRoot = '/tmp/fakewin'
$script:fail = 0
function Check($name, $cond, $detail = '') { if ($cond) { "PASS  $name" } else { $script:fail++; "FAIL  $name  $detail" } }
function Run-Installer($ext, $path, $a, $exit = 0) {
  $env:FAKE_EXIT = "$exit"; Remove-Item /tmp/fakewin/last_args, /tmp/fakewin/last_bin -ErrorAction SilentlyContinue
  $Ansible = [pscustomobject]@{ Result = $null; Failed = $false }
  & ([scriptblock]::Create($inst)) -Path $path -Extension $ext -Arguments $a
  $argv = if (Test-Path /tmp/fakewin/last_args) { @(Get-Content /tmp/fakewin/last_args) } else { @() }
  [pscustomobject]@{ Code = $Ansible.Result.exit_code; Argv = $argv; Bin = (Get-Content /tmp/fakewin/last_bin -ErrorAction SilentlyContinue) }
}
# ---- installer: exact command lines ------------------------------------------------------------
$r = Run-Installer '.msi' 'C:\Temp\syn deploy\installer.msi' '/qn /norestart'
Check 'msi -> msiexec /i "<path with space>" /qn /norestart' ($r.Bin -like '*msiexec.exe' -and ($r.Argv -join '|') -eq '/i|C:\Temp\syn deploy\installer.msi|/qn|/norestart') ($r.Argv -join '|')
$r = Run-Installer '.msp' 'C:\Temp\p.msp' '/qn /norestart'
Check 'msp -> msiexec /p <path> /qn /norestart' (($r.Argv -join '|') -eq '/p|C:\Temp\p.msp|/qn|/norestart') ($r.Argv -join '|')
$r = Run-Installer '.msu' 'C:\Temp\kb.msu' '/quiet /norestart'
Check 'msu -> wusa.exe <path> /quiet /norestart' ($r.Bin -like '*wusa.exe' -and ($r.Argv -join '|') -eq 'C:\Temp\kb.msu|/quiet|/norestart') ($r.Argv -join '|')
$r = Run-Installer '.exe' '/tmp/fake win/installer.exe' '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART'
Check 'exe (path containing a space) runs with switches' (($r.Argv -join '|') -eq '/VERYSILENT|/SUPPRESSMSGBOXES|/NORESTART') ($r.Argv -join '|')
$r = Run-Installer '.msi' 'C:\Temp\a.msi' '/qn INSTALLDIR="C:\Program Files\X" TRANSFORMS=a.mst'
Check 'msi quoted property survives as ONE argument' ($r.Argv -contains 'INSTALLDIR=C:\Program Files\X') ($r.Argv -join '|')
$r = Run-Installer '.exe' '/tmp/fake win/installer.exe' ''
Check 'exe with no args does not crash (empty ArgumentList handled)' ($r.Code -eq 0 -and (($r.Argv -join '') -eq '')) "code=$($r.Code)"
# ---- installer: exit codes are captured, not swallowed --------------------------------------------
foreach ($c in 0, 1, 7, 194) { $r = Run-Installer '.exe' '/tmp/fake win/installer.exe' '/S' $c; Check "exit code $c captured exactly (Linux caps exit codes at 255; Windows 32-bit codes are covered by the Ansible-level test)" ($r.Code -eq $c) "got $($r.Code)" }
# ---- installer: unsupported type throws -----------------------------------------------------------------
$threw = $false; try { Run-Installer '.ps1' 'C:\x.ps1' '' | Out-Null } catch { $threw = $_.Exception.Message -like '*Unsupported installer type*' }
Check 'unsupported extension throws (never executes arbitrary file types)' $threw

# ---- folder verification against real trees ----------------------------------------------------------
function Sha($p) { (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLower() }
$root = Join-Path ([IO.Path]::GetTempPath()) ('vf' + [guid]::NewGuid().ToString('N')); New-Item -ItemType Directory "$root/sub/deep" -Force | Out-Null
'A' | Set-Content "$root/a.txt"; 'B' | Set-Content "$root/sub/b.txt"; 'C' | Set-Content "$root/sub/deep/c.txt"
$man = @('a.txt', 'sub/b.txt', 'sub/deep/c.txt') | ForEach-Object { @{ path = $_; sha256 = (Sha "$root/$_") } }
function Run-Folder($m) { $Ansible = [pscustomobject]@{ Result = $null; Failed = $false }; & ([scriptblock]::Create($folder)) -Root $root -ManifestJson ($m | ConvertTo-Json -AsArray -Compress); $Ansible }
$a = Run-Folder $man;  Check 'folder verify: all 3 nested files match => pass' (-not $a.Failed -and $a.Result.verified -eq 3) ($a.Result | ConvertTo-Json -Compress)
'TAMPER' | Set-Content "$root/sub/b.txt"
$a = Run-Folder $man;  Check 'folder verify: modified file => FAILS and names it' ($a.Failed -and ($a.Result.problems -join ' ') -like '*checksum mismatch: sub/b.txt*') ($a.Result | ConvertTo-Json -Compress)
Remove-Item "$root/sub/deep/c.txt"
$a = Run-Folder $man;  Check 'folder verify: missing file => FAILS and names it' ($a.Failed -and ($a.Result.problems -join ' ') -like '*missing: sub/deep/c.txt*') ($a.Result | ConvertTo-Json -Compress)

# ---- app / hotfix detection (Windows-only cmdlets mocked) -------------------------------------------------
function Get-ItemProperty { [CmdletBinding()] param($Path) $global:FakeApps }
function Get-HotFix { [CmdletBinding()] param($Id) if ($global:FakeHot -contains $Id) { [pscustomobject]@{ HotFixID = $Id } } }
$global:FakeApps = @([pscustomobject]@{ DisplayName = '7-Zip 24.08 (x64)' }, [pscustomobject]@{ DisplayName = 'Mozilla Firefox' }); $global:FakeHot = @('KB5034441')
function Run-Detect($names) { $Ansible = [pscustomobject]@{ Result = $null; Failed = $false }; & ([scriptblock]::Create($detect)) -Names $names; $Ansible }
$a = Run-Detect @('7-Zip');                Check 'detect: wildcard display-name match => pass' (-not $a.Failed)
$a = Run-Detect @('7-Zip', 'Firefox');     Check 'detect: several apps all present => pass' (-not $a.Failed)
$a = Run-Detect @('Chrome');               Check 'detect: absent app => FAILS and names it' ($a.Failed -and $a.Result.not_found -contains 'Chrome')
$a = Run-Detect @('KB5034441');            Check 'detect: installed KB => pass' (-not $a.Failed)
$a = Run-Detect @('KB9999999');            Check 'detect: missing KB => FAILS' ($a.Failed -and $a.Result.not_found -contains 'KB9999999')
$a = Run-Detect @('7-Zip', 'KB9999999');   Check 'detect: mixed, one missing => FAILS listing only the missing' ($a.Failed -and ($a.Result.not_found -join ',') -eq 'KB9999999')
Remove-Item $root -Recurse -Force
"`n$script:fail failure(s)"; exit $script:fail
