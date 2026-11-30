# Syntrix versioned backup - Windows snapshot (runs ON the target over WinRM).
# Usage: snapshot_windows.ps1 <params.json>
# params: snapshot_id, resolved_paths [{path,type}], exclude_patterns [..],
#         include_system_settings, system_files [..]
# Builds %TEMP%\syntrix_snap_<id>\, packs <same>.zip and writes <same>.manifest.json.
# Prints one line:  SYNTRIX_SNAPSHOT={json}   (the playbook reads the paths from it)
# Reparse points (symlinks / junctions) are never followed.
param([Parameter(Mandatory = $true)][string]$ParamsPath)
$ErrorActionPreference = 'Stop'
$p = Get-Content -Raw -Path $ParamsPath | ConvertFrom-Json
$sid = $p.snapshot_id
$work = Join-Path $env:TEMP "syntrix_snap_$sid"
$zip = "$work.zip"
$manifestOut = "$work.manifest.json"
$profileDir = $env:USERPROFILE.TrimEnd('\')
$patterns = @($p.exclude_patterns)
if (Test-Path $work) { Remove-Item $work -Recurse -Force }
foreach ($d in 'system_settings\fs', 'system_settings\exports', 'files') { New-Item -ItemType Directory -Force -Path (Join-Path $work $d) | Out-Null }

$files = [ordered]@{}
$warnings = New-Object System.Collections.ArrayList

function Test-Excluded([string[]]$parts) {
    foreach ($part in $parts) { foreach ($pat in $patterns) { if ($part -like $pat) { return $true } } }
    return $false
}

function Add-One([string]$src, [string]$arc, [string]$cat, $dest) {
    $target = Join-Path $work ($arc -replace '/', '\')
    New-Item -ItemType Directory -Force -Path (Split-Path $target) | Out-Null
    Copy-Item -LiteralPath $src -Destination $target -Force
    $item = Get-Item -LiteralPath $target
    $files[$arc] = [ordered]@{
        sha256   = (Get-FileHash -Algorithm SHA256 -LiteralPath $target).Hash.ToLower()
        size     = [int64]$item.Length
        category = $cat
        dest     = $dest
    }
}

function Walk([string]$src, [string]$arcRoot, [string]$cat, [string]$destRoot, [string[]]$relParts = @()) {
    $it = Get-Item -LiteralPath $src -Force -ErrorAction SilentlyContinue
    if (-not $it) { [void]$warnings.Add("not found: $src"); return }
    if ($it.Attributes -band [IO.FileAttributes]::ReparsePoint) { [void]$warnings.Add("skipped link: $src"); return }
    if (-not $it.PSIsContainer) {
        try { Add-One $src $arcRoot $cat $destRoot } catch { [void]$warnings.Add("unreadable: $src ($($_.Exception.Message))") }
        return
    }
    foreach ($child in Get-ChildItem -LiteralPath $src -Force -ErrorAction SilentlyContinue) {
        if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
        if (Test-Excluded ($relParts + $child.Name)) { continue }
        $sub = ($relParts + $child.Name) -join '/'
        if ($child.PSIsContainer) {
            Walk $child.FullName $arcRoot $cat $destRoot ($relParts + $child.Name)
        } else {
            try {
                Add-One $child.FullName "$arcRoot/$sub" $cat ($destRoot.TrimEnd('\') + '\' + ($sub -replace '/', '\'))
            } catch { [void]$warnings.Add("unreadable: $($child.FullName) ($($_.Exception.Message))") }
        }
    }
}

function Add-Export([string]$name, [string]$kind) {
    $arc = "system_settings/exports/$name"
    $path = Join-Path $work ($arc -replace '/', '\')
    if (Test-Path -LiteralPath $path) {
        $files[$arc] = [ordered]@{
            sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLower()
            size = [int64](Get-Item -LiteralPath $path).Length
            category = 'system_setting'; dest = $null; export = $true; kind = $kind
        }
    }
}

if ($p.include_system_settings) {
    $exp = Join-Path $work 'system_settings\exports'
    # firewall rules
    try { & netsh advfirewall export (Join-Path $exp 'firewall.wfw') | Out-Null; Add-Export 'firewall.wfw' 'firewall' }
    catch { [void]$warnings.Add("firewall export failed: $($_.Exception.Message)") }
    # environment variables (Machine + User) as JSON
    try {
        $env_doc = [ordered]@{ Machine = [ordered]@{}; User = [ordered]@{} }
        foreach ($scope in 'Machine', 'User') {
            $vars = [Environment]::GetEnvironmentVariables($scope)
            foreach ($k in ($vars.Keys | Sort-Object)) { $env_doc[$scope][$k] = [string]$vars[$k] }
        }
        [IO.File]::WriteAllText((Join-Path $exp 'env_vars.json'), ($env_doc | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding $false))
        Add-Export 'env_vars.json' 'env_vars'
    } catch { [void]$warnings.Add("env export failed: $($_.Exception.Message)") }
    # installed software: registry uninstall keys (always) + winget manifest (best effort)
    try {
        $keys = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*', 'HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
        $sw = Get-ItemProperty $keys -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName } |
            Select-Object DisplayName, DisplayVersion, Publisher | Sort-Object DisplayName
        [IO.File]::WriteAllText((Join-Path $exp 'installed_software.json'), (ConvertTo-Json @($sw) -Depth 3), (New-Object Text.UTF8Encoding $false))
        Add-Export 'installed_software.json' 'software'
    } catch { [void]$warnings.Add("software list failed: $($_.Exception.Message)") }
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        try { & winget export -o (Join-Path $exp 'winget.json') --accept-source-agreements 2>&1 | Out-Null; Add-Export 'winget.json' 'winget' }
        catch { [void]$warnings.Add('winget export failed (needs an interactive user session)') }
    }
    # scheduled task metadata
    try {
        $tasks = Get-ScheduledTask -ErrorAction Stop | Select-Object TaskName, TaskPath, State
        [IO.File]::WriteAllText((Join-Path $exp 'scheduled_tasks.json'), (ConvertTo-Json @($tasks) -Depth 3), (New-Object Text.UTF8Encoding $false))
        Add-Export 'scheduled_tasks.json' 'scheduled_tasks'
    } catch { [void]$warnings.Add("scheduled tasks export failed: $($_.Exception.Message)") }
    # verbatim system files (hosts ...)
    foreach ($sf in @($p.system_files)) {
        $drive = $sf.Substring(0, 1)
        Walk $sf ("system_settings/fs/$drive/" + ($sf.Substring(3) -replace '\\', '/')) 'system_setting' $sf
    }
}

foreach ($item in @($p.resolved_paths)) {
    $path = [Environment]::ExpandEnvironmentVariables([string]$item.path).TrimEnd('\')
    $isDir = Test-Path -LiteralPath $path -PathType Container
    $cat = if ($item.type -eq 'folder' -or $isDir) { 'folder' } else { 'file' }
    if ($path -eq $profileDir -or $path.StartsWith($profileDir + '\', [StringComparison]::OrdinalIgnoreCase)) {
        $rel = $path.Substring($profileDir.Length).TrimStart('\')
        Walk $path ("files/home/" + ($rel -replace '\\', '/')).TrimEnd('/') $cat ('%USERPROFILE%\' + $rel).TrimEnd('\')
    } else {
        $drive = $path.Substring(0, 1)
        Walk $path ("files/abs/$drive/" + ($path.Substring(3) -replace '\\', '/')) $cat $path
    }
}

$meta = [ordered]@{
    snapshot_id = $sid; os_family = 'windows'; hostname = $env:COMPUTERNAME; home = $profileDir
    created = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ'); warnings = @($warnings)
}
$doc = [ordered]@{ meta = $meta; files = $files }
$json = $doc | ConvertTo-Json -Depth 6
[IO.File]::WriteAllText((Join-Path $work 'manifest.json'), $json, (New-Object Text.UTF8Encoding $false))
Copy-Item (Join-Path $work 'manifest.json') $manifestOut -Force

if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path (Join-Path $work '*') -DestinationPath $zip -Force
Remove-Item $work -Recurse -Force

$summary = [ordered]@{ files = $files.Count; warnings = $warnings.Count; archive = $zip; manifest = $manifestOut }
Write-Output ('SYNTRIX_SNAPSHOT=' + ($summary | ConvertTo-Json -Compress))
foreach ($w in ($warnings | Select-Object -First 50)) { Write-Output "WARN $w" }
