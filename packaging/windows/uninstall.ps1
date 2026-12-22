param(
    [string]$InstallDir,
    [string]$StartMenuDir,
    [string]$CredentialTarget = 'tandem/anthropic-api-key'
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $env:SystemRoot
$cmdkey = "$env:SystemRoot\System32\cmdkey.exe"

function Say($text) { Write-Host $text }
function Fail($text) { throw [System.ApplicationException]::new($text) }

function Ask($question) {
    Write-Host "$question [y/N] " -NoNewline
    $answer = [Console]::ReadLine()
    if ($null -eq $answer) { Write-Host ''; return $false }
    return $answer.Trim() -match '^(y|yes)$'
}

function Remove-Tree($path) {
    if (-not (Test-Path -LiteralPath $path)) { return }
    $ErrorActionPreference = 'Continue'  # a file somebody has open must not end the whole script
    try { Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop } catch { }
    if ($path.Contains('%')) { return }  # cmd would read it as another path
    if (Test-Path -LiteralPath $path) { & "$env:SystemRoot\System32\cmd.exe" /d /c "rd /s /q `"\\?\$path`"" 2>$null }
}

# Another program may have a shortcut called tandem: leave that one alone.
function Test-OurShortcut($path) {
    $shell = New-Object -ComObject WScript.Shell
    try { if ($shell.CreateShortcut($path).Arguments -eq '-E launch.pyw') { return $true } } catch { }
    # Windows can't read one from a path with some non-English characters.
    $copy = "$env:PUBLIC\$([guid]::NewGuid()).lnk"
    try {
        Copy-Item -LiteralPath $path -Destination $copy -Force
        return $shell.CreateShortcut($copy).Arguments -eq '-E launch.pyw'
    } catch { return $false } finally { Remove-Item -LiteralPath $copy -Force -ErrorAction SilentlyContinue }
}

function Test-InUse($envDir) {
    foreach ($name in 'python.exe', 'pythonw.exe') {
        $exe = Join-Path $envDir "Scripts\$name"
        if (-not (Test-Path -LiteralPath $exe)) { continue }
        try { [IO.File]::Open($exe, 'Open', 'ReadWrite', 'None').Close() } catch { return $true }
    }
    return $false
}

function Test-StoredKey {
    $list = & $cmdkey /list | Out-String
    return $list -match ('target=' + [regex]::Escape($CredentialTarget) + '\s')
}

function Uninstall-Tandem {
    $root = $InstallDir
    if (-not $root -and $env:LOCALAPPDATA) { $root = Join-Path $env:LOCALAPPDATA 'Programs\tandem' }
    $menu = $StartMenuDir
    if (-not $menu) { $menu = [Environment]::GetFolderPath('Programs') }

    $envs = @()
    $marker = $null
    if ($root -and (Test-Path -LiteralPath $root)) {
        $root = (Get-Item -LiteralPath $root).FullName
        $envs = @(Get-ChildItem -LiteralPath $root -Directory | Where-Object { $_.Name -match '^app-\d+$' })
        $marker = Join-Path $root 'installed.json'
    }
    $links = @()
    if ($menu) {
        $links = @('tandem.lnk', 'tandem for Claude.lnk' | ForEach-Object { Join-Path $menu $_ } |
            Where-Object { (Test-Path -LiteralPath $_) -and (Test-OurShortcut $_) })
    }
    $installed = $envs.Count -gt 0 -or ($marker -and (Test-Path -LiteralPath $marker))

    # Only what tandem itself writes: another program may use a folder with the same name.
    $data = @()
    if ($env:APPDATA) { $data += @{ path = (Join-Path $env:APPDATA 'tandem'); what = 'your settings and saved preferences'; names = 'config.toml', 'config-*.tmp', 'preferences.md', 'setup.json', 'tips.json' } }
    if ($env:LOCALAPPDATA) { $data += @{ path = (Join-Path $env:LOCALAPPDATA 'tandem'); what = 'activity and crash logs, and your Claude login if you logged in'; names = 'logs', 'workdir', 'login', 'tools' } }
    foreach ($d in $data) {
        $names = $d.names
        $d.files = @(Get-ChildItem -LiteralPath $d.path -Force -ErrorAction SilentlyContinue |
            Where-Object { $name = $_.Name; @($names | Where-Object { $name -like $_ }).Count } | ForEach-Object { $_.FullName })
    }
    $data = @($data | Where-Object { $_.files.Count })
    $hasKey = Test-StoredKey

    if (-not $installed -and -not $links.Count) {
        Say 'tandem is not installed here.'
        if ($data.Count -eq 0 -and -not $hasKey) { return }
    } else {
        if (-not (Ask 'Remove tandem from this computer?')) { Say 'Nothing was removed.'; return }
        if ($envs | Where-Object { Test-InUse $_.FullName }) {
            Fail 'tandem is running. Right-click its icon next to the clock, choose Quit, then try again. Nothing was removed.'
        }
        foreach ($link in $links) { Remove-Item -LiteralPath $link -Force }
        foreach ($e in $envs) { Remove-Tree $e.FullName }
        if (@($envs | Where-Object { Test-Path -LiteralPath $_.FullName }).Count) {
            Fail "Some files in $root could not be deleted. Restart your computer and run this again. Your settings, logs, login and API key were kept."
        }
        if ($marker -and (Test-Path -LiteralPath $marker)) { Remove-Item -LiteralPath $marker -Force }
        if ($root -and (Test-Path -LiteralPath $root) -and -not (Get-ChildItem -LiteralPath $root -Force)) {
            Remove-Item -LiteralPath $root -Force
        }
        Say 'tandem was removed.'
    }

    if ($data.Count -eq 0 -and -not $hasKey) { return }
    Say ''
    Say 'These personal items are still on this computer:'
    foreach ($d in $data) { Say "  - $($d.what): $($d.path)" }
    if ($hasKey) { Say "  - your saved Anthropic API key (in Windows Credential Manager, named $CredentialTarget)" }
    if (-not (Ask 'Delete them too?')) { Say 'They were kept.'; return }

    if ($hasKey) { & $cmdkey "/delete:$CredentialTarget" | Out-Null }  # first: nothing may get in its way
    foreach ($d in $data) {
        foreach ($file in $d.files) { Remove-Tree $file }
        if ((Test-Path -LiteralPath $d.path) -and -not (Get-ChildItem -LiteralPath $d.path -Force)) {
            Remove-Item -LiteralPath $d.path -Force -ErrorAction SilentlyContinue
        }
    }
    $left = @($data | ForEach-Object { $_.files } | Where-Object { Test-Path -LiteralPath $_ })
    $problems = @()
    if ($hasKey) {
        if (Test-StoredKey) { $problems += 'The API key could not be deleted. Remove it in Windows Credential Manager.' }
        else { Say 'The API key was deleted.' }
    }
    if ($left.Count) { $problems += "Some files could not be deleted, probably because a program has them open: $($left -join ', ')" }
    if ($problems.Count) { Fail ($problems -join "`r`n") }
    Say 'They were deleted.'
}

try {
    Uninstall-Tandem
    Say ''
    Say 'Python and downloaded speech models were not touched.'
} catch [System.ApplicationException] {
    Say ''
    Say $_.Exception.Message
    exit 1
} catch {
    Say ''
    Say "Something went wrong while removing tandem: $($_.Exception.Message)"
    exit 1
}
