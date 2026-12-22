# Really installs, upgrades, breaks, repairs and removes tandem. For a throw-away build machine
# only: it refuses to run anywhere else.
param(
    [Parameter(Mandatory)][string]$Msi,
    [Parameter(Mandatory)][string]$OldMsi,  # the same app as a lower version
    [Parameter(Mandatory)][string]$Out      # logs and screenshots
)
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true') { throw 'This installs tandem. It only runs on a GitHub build machine.' }
New-Item -ItemType Directory -Force $Out | Out-Null
$Out = (Resolve-Path -LiteralPath $Out).ProviderPath
$app = "$env:LOCALAPPDATA\Programs\tandem-app"
$menu = "$([Environment]::GetFolderPath('Programs'))\tandem.lnk"
$logs = "$env:LOCALAPPDATA\tandem\logs"
$settings = "$env:APPDATA\tandem"
$login = "$env:LOCALAPPDATA\tandem\login"
$tools = "$env:LOCALAPPDATA\tandem\tools"  # where tandem would download ant to
$keyName = 'tandem/anthropic-api-key'  # a made-up key; this machine has no real one

Add-Type -AssemblyName System.Windows.Forms, System.Drawing, UIAutomationClient, UIAutomationTypes
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public static class Win {
    delegate bool Each(IntPtr window, IntPtr extra);
    [DllImport("user32.dll")] static extern bool EnumWindows(Each each, IntPtr extra);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr window, StringBuilder text, int max);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr window);
    public static IntPtr Find(string title) {
        IntPtr found = IntPtr.Zero;
        EnumWindows((window, extra) => {
            var text = new StringBuilder(256);
            GetWindowText(window, text, 256);
            if (IsWindowVisible(window) && text.ToString() == title) found = window;
            return found == IntPtr.Zero;
        }, IntPtr.Zero);
        return found;
    }
}
'@

function Check($ok, $what) {
    if (-not $ok) { Save-Screen 'failed'; throw "FAILED: $what" }
    Write-Host "ok: $what"
}
function Save-Screen($name) {
    $size = [Windows.Forms.SystemInformation]::VirtualScreen
    $picture = New-Object Drawing.Bitmap $size.Width, $size.Height
    $draw = [Drawing.Graphics]::FromImage($picture)
    $draw.CopyFromScreen($size.Location, [Drawing.Point]::Empty, $size.Size)
    $picture.Save("$Out\$name.png")
    $draw.Dispose(); $picture.Dispose()
}
function Wait-Until([scriptblock]$test, $seconds = 90) {
    $end = (Get-Date).AddSeconds($seconds)
    while ((Get-Date) -lt $end) {
        if (& $test) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}
function Wait-Window($title, $seconds = 90) { Wait-Until { [Win]::Find($title) -ne [IntPtr]::Zero } $seconds }
function Get-Tandem { @(Get-Process pythonw -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$app\*" }) }
function Stop-Tandem {
    Get-Process tandem, pythonw -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$app\*" } | Stop-Process -Force
    Start-Sleep 2
}
function Invoke-Msi($name, [string[]]$arguments) {
    $all = $arguments + @('/l*v', "`"$Out\$name.log`"", '/norestart')
    $run = Start-Process msiexec.exe -ArgumentList $all -PassThru
    $null = $run.Handle
    Check ($run.WaitForExit(600000) -and $run.ExitCode -eq 0) "msiexec $name (code $($run.ExitCode))"
}
function Get-Entry {
    @(Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*' -ErrorAction SilentlyContinue |
        Where-Object { $_.DisplayName -eq 'tandem' })
}
function Test-Key { (cmdkey /list | Out-String) -match [regex]::Escape("target=$keyName") }
function Set-PersonalFiles {
    New-Item -ItemType Directory -Force $settings, "$login\configs", "$login\credentials", "$login\new-left", $tools | Out-Null
    Set-Content "$tools\ant-2.23.0.exe" 'x' -Encoding ASCII
    Set-Content "$settings\config.toml" 'speed = "careful"' -Encoding ASCII
    Set-Content "$settings\not-tandems.txt" 'somebody else' -Encoding ASCII
    Set-Content "$login\active_config" 'tandem' -Encoding ASCII
    Set-Content "$login\configs\tandem.json" '{}' -Encoding ASCII
    Set-Content "$login\credentials\tandem.json" '{}' -Encoding ASCII
    cmdkey "/generic:$keyName" /user:x /pass:not-a-real-key | Out-Null
}
function Test-PersonalFiles {
    (Test-Path "$settings\config.toml") -and (Test-Path "$login\credentials\tandem.json") -and (Test-Path "$tools\ant-2.23.0.exe") -and (Test-Key)
}
function Assert-SetupWindow($name, $why) {
    Check (Wait-Window 'tandem setup') "$why opens the setup window"
    Start-Sleep 3
    Save-Screen $name
}

# ------------------------------------------------------------------ install (the lower version)
Invoke-Msi 'install-old' '/i', "`"$OldMsi`"", '/passive'
Assert-SetupWindow '1-after-install' 'installing'
$entry = @@(Get-Entry)
Check ($entry.Count -eq 1 -and $entry[0].Publisher -eq 'Tanmay Kallakuri' -and $entry[0].DisplayVersion -eq '0.0.9' -and $entry[0].DisplayIcon) 'listed in Installed apps with name, version, publisher and icon'
Check (Test-Path -LiteralPath $menu) 'Start menu entry'
$running = Get-Tandem
Check ($running.Count -ge 1) 'tandem runs from its own folder'
$modules = @($running | ForEach-Object { $_.Modules } | Where-Object { $_.ModuleName -match '^(python\d+|msvcp\d+|vcruntime\d+)[_\d]*\.dll$' })
$modules | ForEach-Object { $_.FileName } | Sort-Object -Unique | Tee-Object "$Out\libraries-used.txt"
Check ($modules.Count -gt 0 -and -not ($modules | Where-Object { $_.FileName -notlike "$app\*" })) 'Python and the Visual C++ runtime come from tandem'

Stop-Tandem
Start-Process -FilePath $menu
Assert-SetupWindow '2-start-menu-first-start' 'a first start from the Start menu'
# Lets comtypes write its generated code, which removal has to take away again.
& "$app\runtime\python.exe" -c 'import uiautomation; uiautomation.GetRootControl().Name'
Check ($LASTEXITCODE -eq 0) 'UI Automation works'
$found = & "$app\runtime\python.exe" -c 'from tandem.login import find_ant; print(find_ant())'
Check ($found -eq "$app\tools\ant.exe") "the login uses the ant tool that was installed ($found)"

# ------------------------------------------------------------------ upgrade while it runs
Set-PersonalFiles
$before = (Get-Tandem).Id
Invoke-Msi 'upgrade' '/i', "`"$Msi`"", '/passive'
Check (-not (Get-Process -Id $before -ErrorAction SilentlyContinue)) 'the running tandem was closed first'
$entry = @@(Get-Entry)
Check ($entry.Count -eq 1 -and $entry[0].DisplayVersion -ne '0.0.9') 'the upgrade replaced the old version'
Check (Test-PersonalFiles) 'the upgrade kept settings, sign-in and key'
Assert-SetupWindow '3-after-upgrade' 'an upgrade before setup was finished'
$quit = Select-String -Path "$Out\upgrade.log" -Pattern 'QuitTandem' | Select-Object -First 3
$quit | ForEach-Object { $_.Line }

# ------------------------------------------------------------------ a later start
Stop-Tandem
Set-Content "$settings\setup.json" '{"version": 1}' -Encoding ASCII
Start-Process -FilePath $menu
Check (Wait-Until { (Get-Tandem).Count -ge 1 } 30) 'a later start runs'
Start-Sleep 12
Save-Screen '4-later-start'
Check ((Get-Tandem).Count -ge 1 -and [Win]::Find('tandem setup') -eq [IntPtr]::Zero) 'a later start only puts the icon by the clock'
Stop-Tandem

# ------------------------------------------------------------------ settings it can't read
Set-Content "$settings\config.toml" 'speed = ' -Encoding ASCII
Start-Process -FilePath $menu
Check (Wait-Window "tandem couldn't start" 60) 'a broken settings file is explained in a window'
Save-Screen '5-bad-settings'
Stop-Tandem
Set-Content "$settings\config.toml" 'speed = "careful"' -Encoding ASCII

# ------------------------------------------------------------------ repair
$lost = "$app\runtime\Lib\site-packages\qasync\__init__.py"
Remove-Item -LiteralPath $lost
# Without the downloaded file: repair has to work from the copy Windows keeps.
Move-Item -LiteralPath $Msi "$Msi.away"
Start-Process -FilePath $menu
Check (Wait-Window "tandem couldn't start" 60) 'a deleted file is noticed and explained'
Start-Sleep 1
Save-Screen '6-damaged'
$window = [Windows.Automation.AutomationElement]::FromHandle([Win]::Find("tandem couldn't start"))
$button = $window.FindFirst('Descendants', (New-Object Windows.Automation.PropertyCondition ([Windows.Automation.AutomationElement]::NameProperty), 'Repair'))
Check ($null -ne $button) 'the window offers Repair'
$button.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
Check (Wait-Until { Test-Path -LiteralPath $lost } 300) 'Repair puts the file back'
Check (Wait-Until { (Get-Tandem).Count -ge 1 } 120) 'and tandem starts again'
Start-Sleep 8
Save-Screen '7-after-repair'
Check ([Win]::Find("tandem couldn't start") -eq [IntPtr]::Zero) 'without a complaint'
Move-Item -LiteralPath "$Msi.away" $Msi

# ------------------------------------------------------------------ remove, keeping personal files
Set-PersonalFiles
$code = @(Get-Entry)[0].PSChildName
$run = Start-Process msiexec.exe -ArgumentList '/x', $code, '/passive', '/l*v', "`"$Out\remove-keep.log`"" -PassThru
$null = $run.Handle
Check (Wait-Window 'Remove tandem' 300) 'removing asks about personal files'
Start-Sleep 1
Save-Screen '8-remove-question'
[Win]::SetForegroundWindow([Win]::Find('Remove tandem')) | Out-Null
[Windows.Forms.SendKeys]::SendWait('{ENTER}')  # the default answer
Check (Wait-Until { [Win]::Find('Remove tandem') -eq [IntPtr]::Zero } 30) 'the question closes'
Check ($run.WaitForExit(300000) -and $run.ExitCode -eq 0) 'removal finishes'
Check (-not (Test-Path -LiteralPath $app)) "nothing is left in the program folder"
Check (-not (Test-Path -LiteralPath $menu) -and @(Get-Entry).Count -eq 0) 'Start menu and Installed apps entries are gone'
Check ((Get-Tandem).Count -eq 0) 'nothing is still running'
Check (Test-PersonalFiles) 'by default settings, sign-in and key are kept'

# ------------------------------------------------------------------ a fresh install, then remove everything
Remove-Item "$settings\setup.json" -ErrorAction SilentlyContinue
Remove-Item "$settings\config.toml"
Invoke-Msi 'install-silent' '/i', "`"$Msi`"", '/qn'
Start-Sleep 5
Check ((Get-Tandem).Count -eq 0) 'a silent install does not start tandem'
Start-Process -FilePath $menu
Assert-SetupWindow '9-fresh-install-first-start' 'a first start of this version'
Set-PersonalFiles
Invoke-Msi 'remove-all' '/x', @(Get-Entry)[0].PSChildName, '/qn', 'REMOVEDATA=1'
Check (-not (Test-Path -LiteralPath $app)) 'removed again'
Check (-not (Test-Path "$settings\config.toml") -and -not (Test-Path $logs) -and -not (Test-Path $login) -and -not (Test-Path $tools) -and -not (Test-Key)) 'REMOVEDATA=1 deletes settings, logs, login and key'
Check (Test-Path "$settings\not-tandems.txt") 'files tandem did not make stay'
'ALL CHECKS PASSED'
