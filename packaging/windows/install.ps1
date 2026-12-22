param(
    [string]$InstallDir,
    [string]$StartMenuDir,
    [string]$PackageIndex,
    [ValidateSet('auto', 'yes', 'no')][string]$HasNvidia = 'auto'
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $env:SystemRoot  # nothing lying next to the download gets run
$script:newEnv = $null
$script:createdRoot = $false
$script:before = @()  # files to put back if the installation fails
$isolated = @('-I', '-X', 'utf8')  # Python: no modules from the current folder, no PYTHON... settings
$log = Join-Path $env:TEMP 'tandem-setup.log'

function Say($text) { Write-Host $text }
function Fail($text) { throw [System.ApplicationException]::new($text) }

# Returns $false when there is nobody to answer, so nothing is ever assumed.
function Ask($question, [bool]$default) {
    $hint = if ($default) { '[Y/n]' } else { '[y/N]' }
    Write-Host "$question $hint " -NoNewline
    $answer = [Console]::ReadLine()
    if ($null -eq $answer) { Write-Host ''; return $false }
    if ($answer.Trim() -eq '') { return $default }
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

function Save-Before($path) {
    $bytes = $null
    if (Test-Path -LiteralPath $path) { $bytes = [IO.File]::ReadAllBytes($path) }
    $script:before += @{ path = $path; bytes = $bytes }
}

function Restore-Before {
    foreach ($file in $script:before) {
        try {
            if ($null -ne $file.bytes) { [IO.File]::WriteAllBytes($file.path, $file.bytes) }
            else { Remove-Item -LiteralPath $file.path -Force -ErrorAction SilentlyContinue }
        } catch { }
    }
}

function Test-InUse($envDir) {
    foreach ($name in 'python.exe', 'pythonw.exe') {
        $exe = Join-Path $envDir "Scripts\$name"
        if (-not (Test-Path -LiteralPath $exe)) { continue }
        try { [IO.File]::Open($exe, 'Open', 'ReadWrite', 'None').Close() } catch { return $true }
    }
    return $false
}

function Test-Python($exe, $prefix) {
    $code = "import sys,platform,sysconfig,venv,ensurepip;print('|'.join(['%d.%d' % sys.version_info[:2], platform.machine(), str(int(bool(sysconfig.get_config_var('Py_GIL_DISABLED')))), sysconfig.get_platform(), sys.base_prefix, sys.executable]))"
    try { $out = & $exe @prefix @isolated -c $code 2>$null } catch { return $null }
    if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
    $p = ([string]($out | Select-Object -Last 1)).Split('|')
    if ($p.Count -ne 6 -or $p[0] -ne '3.13') { return $null }
    if ($p[1] -ne 'AMD64') { $script:whyNot = "This computer has an $($p[1]) processor. tandem needs one from Intel or AMD."; $script:never = $true; return $null }
    if ($p[3] -ne 'win-amd64') { $script:whyNot = 'The Python 3.13 on this computer is the 32-bit version. tandem needs the 64-bit one.'; return $null }
    if ($p[2] -ne '0') { $script:whyNot = 'The Python 3.13 on this computer is the "free-threaded" version. tandem needs the ordinary one.'; return $null }
    # The Microsoft Store version hides files it writes under AppData from the Start menu.
    if ($p[4] -match '\\WindowsApps\\') { $script:whyNot = 'The Python from the Microsoft Store does not work with tandem.'; return $null }
    return $p[5]
}

function Find-Python {
    $ErrorActionPreference = 'Continue'
    $env:PYTHON_MANAGER_AUTOMATIC_INSTALL = 'false'
    $launcher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($launcher) {
        $found = Test-Python $launcher.Source @('-3.13')
        if ($found) { return $found }
    }
    foreach ($name in 'python3.13.exe', 'python.exe', 'python3.exe') {
        foreach ($cmd in @(Get-Command $name -CommandType Application -All -ErrorAction SilentlyContinue)) {
            # Skips the placeholder that only opens the Microsoft Store.
            if ($cmd.Source -match '\\WindowsApps\\') { continue }
            $found = Test-Python $cmd.Source @()
            if ($found) { return $found }
        }
    }
    return $null
}

function Invoke-Logged($exe, [string[]]$arguments) {
    $ErrorActionPreference = 'Continue'
    & $exe @arguments 2>&1 | ForEach-Object {
        $line = "$_"
        Add-Content -LiteralPath $log -Value $line -Encoding UTF8
        if ($line -match '^\s*(Collecting|Downloading|Installing collected)') {
            Write-Host "  $($line.Trim())" -ForegroundColor DarkGray
        }
    }
    return $LASTEXITCODE
}

function Get-DownloadProblem {
    $text = (Get-Content -LiteralPath $log -Raw -ErrorAction SilentlyContinue)
    if ($text -match 'THESE PACKAGES DO NOT MATCH THE HASHES') {
        return "A file that was downloaded is not the one tandem expects, so nothing was installed. Try again later. The details are in $log"
    }
    if ($text -match 'No space left|Errno 28|not enough space') {
        return 'Your disk is full. Free up some space, then run the installer again.'
    }
    if ($text -match 'NewConnectionError|ConnectionError|getaddrinfo|Max retries|ProxyError|timed out|CERTIFICATE_VERIFY|SSLError|Connection broken') {
        return "tandem couldn't download what it needs. Check your internet connection, then run the installer again."
    }
    if ($text -match 'Long Path|filename or extension is too long') {
        return 'A folder path on this computer is too long for Windows. Nothing was installed.'
    }
    return "The download or setup step failed. The details are in $log"
}

function Install-Tandem {
    Set-Content -LiteralPath $log -Value "tandem setup $(Get-Date -Format s)" -Encoding UTF8
    foreach ($v in 'PYTHONHOME', 'PYTHONPATH', 'PIP_TARGET', 'PIP_USER', 'PIP_PREFIX') {
        Remove-Item "Env:$v" -ErrorAction SilentlyContinue
    }
    $env:PIP_USER = '0'  # a pip.ini may ask for something else, which can't work here
    try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

    $root = $InstallDir
    if (-not $root) {
        if (-not $env:LOCALAPPDATA) { Fail "Windows didn't say where your app folder is, so nothing was installed." }
        $root = Join-Path $env:LOCALAPPDATA 'Programs\tandem'
    }
    $menu = $StartMenuDir
    if (-not $menu) { $menu = [Environment]::GetFolderPath('Programs') }
    if (-not $menu) { Fail "Windows didn't say where your Start menu is, so nothing was installed." }

    $wheels = @(Get-ChildItem -LiteralPath $PSScriptRoot -Filter 'tandem-*.whl')
    if ($wheels.Count -ne 1) { Fail 'Some files are missing from this folder. Download tandem again and unzip all of it.' }
    $lists = @('requirements.txt', 'requirements-gpu.txt' | ForEach-Object { Join-Path $PSScriptRoot $_ })
    if (@($lists | Where-Object { -not (Test-Path -LiteralPath $_) }).Count) { Fail 'Some files are missing from this folder. Download tandem again and unzip all of it.' }
    $wheel = $wheels[0].FullName
    $version = $wheels[0].Name.Split('-')[1]

    Say "Installing tandem $version"
    Say ''
    if ([Environment]::OSVersion.Version.Build -lt 22000) {
        Say 'Note: tandem is made for Windows 11. It may not work properly on this computer.'
    }

    if ('ARM64' -in $env:PROCESSOR_ARCHITECTURE, $env:PROCESSOR_ARCHITEW6432) {
        Fail 'This computer has an ARM processor. tandem needs one from Intel or AMD. Nothing was changed.'
    }

    $script:whyNot = $null
    $script:never = $false
    $python = Find-Python
    if (-not $python -and $script:never) { Fail "$script:whyNot Nothing was changed." }
    if (-not $python) {
        Say 'tandem needs Python 3.13 (64-bit), and it was not found on this computer.'
        if ($script:whyNot) { Say $script:whyNot }
        Say ''
        Say 'To get it, do one of these:'
        Say '  - Open https://www.python.org/downloads/release/python-31317/ and download'
        Say '    "Windows installer (64-bit)". Newer 3.13 versions have no installer.'
        Say '  - Or open "Terminal" from the Start menu, paste this line and press Enter:'
        Say '      winget install --id Python.Python.3.13 -e'
        Say ''
        Fail 'After installing Python, run "Install tandem" again. Nothing was changed.'
    }

    $marker = Join-Path $root 'installed.json'
    $old = $null
    if (Test-Path -LiteralPath $marker) {
        try { $old = Get-Content -LiteralPath $marker -Raw -Encoding UTF8 | ConvertFrom-Json } catch { }
    }
    $envs = @()
    if (Test-Path -LiteralPath $root) {
        $envs = @(Get-ChildItem -LiteralPath $root -Directory | Where-Object { $_.Name -match '^app-\d+$' })
    }
    while ($envs | Where-Object { Test-InUse $_.FullName }) {
        Say 'tandem is running. Right-click its icon next to the clock and choose Quit.'
        Write-Host 'Then press Enter to continue, or type n to stop. ' -NoNewline
        $answer = [Console]::ReadLine()
        if ($null -eq $answer -or $answer.Trim() -match '^n') { Fail 'Stopped because tandem is still running. Nothing was changed.' }
    }

    $nvidia = $HasNvidia -eq 'yes'
    if ($HasNvidia -eq 'auto') {
        try { $nvidia = [bool](Get-CimInstance Win32_VideoController | Where-Object { $_.Name -match 'NVIDIA' }) } catch { }
    }
    $gpu = $false
    if ($nvidia) {
        Say 'This computer has an NVIDIA graphics card. Extra files make voice control faster'
        Say 'and more accurate. They are a large download (over 1 GB).'
        $gpu = Ask 'Add them?' ([bool]($old -and $old.gpu))
    }

    $needed = if ($gpu) { 5GB } else { 2GB }
    $free = $null
    try { $free = (New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($root))).AvailableFreeSpace } catch { }
    if ($null -ne $free -and $free -lt $needed) {
        Fail "There is not enough free disk space. tandem needs about $($needed / 1GB) GB. Nothing was changed."
    }

    if (-not (Test-Path -LiteralPath $root)) {
        New-Item -ItemType Directory -Path $root | Out-Null
        $script:createdRoot = $true
    }
    $root = (Get-Item -LiteralPath $root).FullName
    $number = 1
    while (Test-Path -LiteralPath (Join-Path $root "app-$number")) { $number++ }
    $script:newEnv = Join-Path $root "app-$number"
    $script:root = $root

    Say ''
    Say 'Preparing a private space for tandem...'
    if ((Invoke-Logged $python ($isolated + @('-m', 'venv', $script:newEnv))) -ne 0) {
        Fail "Python couldn't set up tandem's folder. Repair or reinstall Python 3.13, then try again."
    }
    $envPython = Join-Path $script:newEnv 'Scripts\python.exe'

    Say 'Downloading and installing. This can take several minutes; please leave this window open.'
    # Only the files listed there, checked against their checksums. Then tandem, from this folder.
    $listed = @('--require-hashes', '--only-binary', ':all:', '-r', $lists[0])
    if ($gpu) { $listed += @('-r', $lists[1]) }
    $pip = $isolated + @('-m', 'pip', 'install', '--disable-pip-version-check', '--no-input', '--no-cache-dir', '--progress-bar', 'off')
    if ($PackageIndex) { $listed += @('--index-url', $PackageIndex) }
    if ((Invoke-Logged $envPython ($pip + $listed)) -ne 0) { Fail (Get-DownloadProblem) }
    if ((Invoke-Logged $envPython ($pip + @('--no-deps', '--no-index', $wheel))) -ne 0) { Fail (Get-DownloadProblem) }

    Say 'Checking the installation...'
    if ((Invoke-Logged $envPython ($isolated + @('-c', 'import tandem.app'))) -ne 0) {
        Fail "tandem was downloaded but does not start on this computer. The details are in $log"
    }
    $voiceOk = (Invoke-Logged $envPython ($isolated + @('-c', 'import faster_whisper, ctranslate2, sounddevice, webrtcvad'))) -eq 0

    # Runs tandem with a hidden console, so neither it nor Claude opens a black window.
    $launcher = @'
import ctypes
import os
import subprocess
import sys
import time

os.chdir(os.path.expanduser("~"))
python = os.path.join(os.path.dirname(sys.executable), "python.exe")
started = time.monotonic()
code = subprocess.call([python, "-E", "-P", "-m", "tandem", *sys.argv[1:]],
                       creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
if code and time.monotonic() - started < 60:
    if code == 2:
        text = ("tandem couldn't read your settings file.\n\nFix or delete "
                "%APPDATA%\\tandem\\config.toml, then start tandem again.")
    else:
        text = ("tandem couldn't start.\n\nRun \"Install tandem\" again. Details are in "
                "%LOCALAPPDATA%\\tandem\\logs.")
    ctypes.windll.user32.MessageBoxW(None, text, "tandem", 0x10)
raise SystemExit(code)
'@
    [IO.File]::WriteAllText((Join-Path $script:newEnv 'launch.pyw'), $launcher)

    # Written with %LOCALAPPDATA% where possible: shorter, and safe for non-English user names.
    $shown = $script:newEnv
    $local = $env:LOCALAPPDATA
    if ($local -and $shown.StartsWith($local.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
        $shown = '%LOCALAPPDATA%' + $shown.Substring($local.TrimEnd('\').Length)
    }
    New-Item -ItemType Directory -Path $menu -Force | Out-Null
    $link = Join-Path $menu 'tandem.lnk'
    if ((Test-Path -LiteralPath $link) -and -not (Test-OurShortcut $link)) { $link = Join-Path $menu 'tandem for Claude.lnk' }
    Save-Before $link
    Save-Before $marker
    function Save-Shortcut($path) {
        $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($path)
        $shortcut.TargetPath = "$shown\Scripts\pythonw.exe"
        $shortcut.Arguments = '-E launch.pyw'
        $shortcut.WorkingDirectory = $shown
        $shortcut.Description = 'Tell Claude what you want done on your desktop'
        $shortcut.Save()
    }
    try {
        try { Save-Shortcut $link } catch {
            # Windows can't save directly to a path with some non-English characters.
            $temp = Join-Path $env:PUBLIC "$([guid]::NewGuid()).lnk"
            try {
                Save-Shortcut $temp
                [IO.File]::WriteAllBytes($link, [IO.File]::ReadAllBytes($temp))
            } finally { Remove-Item -LiteralPath $temp -Force -ErrorAction SilentlyContinue }
        }
    } catch {
        Fail "Windows wouldn't create the Start menu shortcut, so the installation was undone."
    }

    $info = @{ version = $version; env = "app-$number"; gpu = $gpu; shortcut = $link } | ConvertTo-Json
    [IO.File]::WriteAllText($marker, $info)
    $done = $script:newEnv
    $script:newEnv = $null

    $other = Join-Path $menu 'tandem for Claude.lnk'  # from when the name 'tandem' was taken
    if ($other -ne $link -and (Test-Path -LiteralPath $other) -and (Test-OurShortcut $other)) {
        Remove-Item -LiteralPath $other -Force -ErrorAction SilentlyContinue
    }
    # What can't be deleted now goes with the next update.
    $running = @($envs | Where-Object { Test-InUse $_.FullName })
    foreach ($e in $envs) { if ($running.FullName -notcontains $e.FullName) { Remove-Tree $e.FullName } }

    Say ''
    Say "tandem $version is installed. Find it in the Start menu under '$([IO.Path]::GetFileNameWithoutExtension($link))'."
    if (-not $voiceOk) {
        Say 'Voice control may not work yet. Install the "Microsoft Visual C++ Redistributable"'
        Say 'from https://aka.ms/vs/17/release/vc_redist.x64.exe to fix it.'
    }
    if ($running.Count) {
        Say 'The version you had is still running. Right-click its icon next to the clock and choose Quit,'
        Say 'then start tandem again to get the new one.'
    } elseif (Ask 'Start tandem now?' $true) {
        try { Start-Process -FilePath $link } catch { Say 'It did not start. Open it from the Start menu instead.' }
    }
}

$lock = New-Object Threading.Mutex($false, 'Local\tandem-setup')
$owned = $false
$finished = $false
try {
    try { $owned = $lock.WaitOne(0) } catch [Threading.AbandonedMutexException] { $owned = $true }
    if (-not $owned) { Fail 'The installer is already running in another window.' }
    Install-Tandem
    $finished = $true
} catch [System.ApplicationException] {
    Say ''
    Say $_.Exception.Message
} catch {
    Add-Content -LiteralPath $log -Value ($_ | Out-String) -ErrorAction SilentlyContinue
    Say ''
    Say "Something unexpected went wrong, so nothing new was installed. The details are in $log"
} finally {
    if ($script:newEnv) {
        Restore-Before
        Remove-Tree $script:newEnv
        if ($script:createdRoot -and -not (Get-ChildItem -LiteralPath $script:root -Force)) {
            Remove-Item -LiteralPath $script:root -Force
        }
    }
    if ($owned) { $lock.ReleaseMutex() }
}
if (-not $finished) { exit 1 }
