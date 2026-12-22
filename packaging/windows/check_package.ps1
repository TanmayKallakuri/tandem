# Installs, starts (without opening the tray) and removes the built zip in a throw-away folder.
param(
    [string]$Zip,
    [string]$Wheels  # folder of already downloaded wheels; without it everything is downloaded
)
$ErrorActionPreference = 'Stop'
if (-not $Zip) {
    $info = Get-Content -LiteralPath "$PSScriptRoot\dist\package.json" -Raw | ConvertFrom-Json
    $Zip = Join-Path "$PSScriptRoot\dist" $info.file
    if ((Get-FileHash -LiteralPath $Zip -Algorithm SHA256).Hash -ne $info.sha256) { throw 'The zip does not match package.json' }
}
$T = Join-Path $env:TEMP "tandem-check-$PID"
$env:APPDATA = "$T\roaming"; $env:LOCALAPPDATA = "$T\local"; $env:TANDEM_SETUP_NOPAUSE = '1'
New-Item -ItemType Directory -Force $env:APPDATA, $env:LOCALAPPDATA | Out-Null
if ($Wheels) { $env:PIP_NO_INDEX = '1'; $env:PIP_FIND_LINKS = ([uri](Resolve-Path -LiteralPath $Wheels).ProviderPath).AbsoluteUri }
Expand-Archive -LiteralPath $Zip -DestinationPath "$T\zip"
$shell = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File')
function Check($ok, $what) { if (-not $ok) { throw "FAILED: $what (left in $T)" }; "ok: $what" }

'n' | & powershell.exe @shell "$T\zip\install.ps1" -StartMenuDir "$T\menu" -HasNvidia no
Check ($LASTEXITCODE -eq 0) 'install'
$app = "$env:LOCALAPPDATA\Programs\tandem\app-1"
Check ((& "$app\Scripts\tandem.exe" --version) -match '^tandem ') 'tandem --version'
& "$app\Scripts\python.exe" -I -c 'import tandem.app'
Check ($LASTEXITCODE -eq 0) 'the app loads'
& "$app\Scripts\python.exe" -I -m pip --disable-pip-version-check check
Check ($LASTEXITCODE -eq 0) 'nothing it needs is missing from the list'
"size: $([math]::Round((Get-ChildItem $app -Recurse -File | Measure-Object Length -Sum).Sum / 1MB)) MB installed"
Check (Test-Path -LiteralPath "$T\menu\tandem.lnk") 'Start menu shortcut'
# The app itself, on a pretend screen: still running after ten seconds, and no errors in its log.
# It goes by another name, so that a tandem you are using doesn't notice it.
$env:QT_QPA_PLATFORM = 'offscreen'
Set-Content -LiteralPath "$T\run.py" -Encoding ASCII -Value @'
import sys
from tandem.win import single
single.TrayServer.__init__.__defaults__ = single.ask_running.__defaults__ = ("tandem-check",)
from tandem.__main__ import main
sys.argv = ["tandem"]
sys.exit(main())
'@
$run = Start-Process "$app\Scripts\python.exe" -ArgumentList '-E', '-P', "`"$T\run.py`"" -WorkingDirectory $app -PassThru -WindowStyle Hidden
$ended = $run.WaitForExit(10000)
if (-not $ended) { Stop-Process -Id $run.Id -Force; $run.WaitForExit() }
Remove-Item Env:QT_QPA_PLATFORM
$log = Get-ChildItem "$env:LOCALAPPDATA\tandem" -Recurse -Filter 'tandem.log' -ErrorAction SilentlyContinue | Get-Content
Check (-not $ended -and -not ($log -cmatch ' (ERROR|CRITICAL) |^Traceback')) "the app runs$(if ($ended) { " (it ended with $($run.ExitCode))" })"
$start = Start-Process "$app\Scripts\pythonw.exe" -ArgumentList '-E launch.pyw --version' -WorkingDirectory $app -PassThru -Wait
Check ($start.ExitCode -eq 0) 'starts through the shortcut launcher'
'y', 'n' | & powershell.exe @shell "$T\zip\uninstall.ps1" -StartMenuDir "$T\menu" -CredentialTarget tandem-test/none
Check ($LASTEXITCODE -eq 0 -and -not (Test-Path -LiteralPath $app)) 'uninstall'
Remove-Item -LiteralPath $T -Recurse -Force -ErrorAction SilentlyContinue
'ALL CHECKS PASSED'
