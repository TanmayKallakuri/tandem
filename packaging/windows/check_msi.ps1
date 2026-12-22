# Unpacks the built .msi into a throw-away folder (nothing is installed) and tries what is in it.
# The settings and logs are throw-away too, the saved API key is never read, and the app goes by
# another name on a pretend screen, so a tandem you are using doesn't notice.
param([string]$Msi)
$ErrorActionPreference = 'Stop'
if (-not $Msi) {
    $info = Get-Content -LiteralPath "$PSScriptRoot\dist\msi.json" -Raw | ConvertFrom-Json
    $Msi = Join-Path "$PSScriptRoot\dist" $info.file
    if ((Get-FileHash -LiteralPath $Msi -Algorithm SHA256).Hash -ne $info.sha256) { throw 'The .msi does not match msi.json' }
}
$T = Join-Path $env:TEMP "tmc-$PID"  # short: an .msi stops at 260 characters
$env:APPDATA = "$T\roaming"; $env:LOCALAPPDATA = "$T\local"; $env:HF_HUB_OFFLINE = '1'
New-Item -ItemType Directory -Force "$env:APPDATA\tandem", $env:LOCALAPPDATA | Out-Null
# No drawn cursor: the throw-away tandem must not touch the real mouse pointer. backend = "cli"
# keeps it away from the saved key.
Set-Content -LiteralPath "$env:APPDATA\tandem\config.toml" -Encoding ASCII -Value 'backend = "cli"', 'drawn_cursor = false'
function Check($ok, $what) { if (-not $ok) { throw "FAILED: $what (left in $T)" }; "ok: $what" }

$unpack = Start-Process msiexec.exe -ArgumentList '/a', "`"$((Resolve-Path -LiteralPath $Msi).ProviderPath)`"", '/qn', "TARGETDIR=`"$T\i`"" -Wait -PassThru
Check ($unpack.ExitCode -eq 0) 'unpacks'
$app = (Get-ChildItem "$T\i" -Recurse -Filter tandem.exe | Select-Object -First 1).DirectoryName
$python = "$app\runtime\python.exe"
"size: $([math]::Round((Get-ChildItem $app -Recurse -File | Measure-Object Length -Sum).Sum / 1MB)) MB installed, $([math]::Round((Get-Item -LiteralPath $Msi).Length / 1MB)) MB .msi"

function Test-Files {
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $run = Start-Process "$app\tandem.exe" -ArgumentList '--check' -Wait -PassThru
    @{ code = $run.ExitCode; ms = $watch.ElapsedMilliseconds }
}
$found = Test-Files
Check ($found.code -eq 0) "tandem.exe finds its files ($($found.ms) ms)"
Rename-Item -LiteralPath "$app\runtime\python313.dll" 'python313.gone'
Check ((Test-Files).code -eq 1) 'tandem.exe notices a missing file'
Rename-Item -LiteralPath "$app\runtime\python313.gone" 'python313.dll'

Check ((& $python -m tandem --version) -match '^tandem ') 'tandem --version'
Check ((& "$app\tools\ant.exe" --version) -match 'ant') 'ant --version'
& $python "$PSScriptRoot\check_msi.py" $app load
Check ($LASTEXITCODE -eq 0) 'imports and libraries'

$run = Start-Process "$app\runtime\pythonw.exe" -ArgumentList "`"$PSScriptRoot\check_msi.py`"", "`"$app`"", 'app', "`"$T\windows.json`"" -PassThru -WindowStyle Hidden
$ended = $run.WaitForExit(120000)  # a first start: Windows checks every file
if (-not $ended) { Stop-Process -Id $run.Id -Force; $run.WaitForExit() }
$log = Get-ChildItem "$env:LOCALAPPDATA\tandem" -Recurse -Filter '*.log' -ErrorAction SilentlyContinue | Get-Content
Check ($ended -and $run.ExitCode -eq 0) "the app starts, and quits when asked$(if ($ended) { " (code $($run.ExitCode))" })"
Check ((Get-Content -LiteralPath "$T\windows.json" -Raw) -match '"tandem setup"') 'a first start opens the setup window'
Check (-not ($log -cmatch ' (ERROR|CRITICAL) |^Traceback')) 'no errors in the log'

$sound = "$T\said.wav"
try {
    Add-Type -AssemblyName System.Speech
    $voice = New-Object System.Speech.Synthesis.SpeechSynthesizer
    $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo 16000, ([System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen), ([System.Speech.AudioFormat.AudioChannel]::Mono)
    $voice.SetOutputToWaveFile($sound, $format)  # to a file: nothing is played
    $voice.Speak('Please open the calculator.')
    $voice.Dispose()
} catch { $sound = '' }
& $python "$PSScriptRoot\check_msi.py" $app speech $sound
$speech = $LASTEXITCODE
if ($speech -ne 3) { Check ($speech -eq 0) 'speech' }

Check ((Test-Files).code -eq 0) 'running it changed none of its files'
Remove-Item -LiteralPath $T -Recurse -Force -ErrorAction SilentlyContinue
if ($speech -eq 3) { 'CHECKS PASSED, EXCEPT SPEECH: NOT TRIED' } else { 'ALL CHECKS PASSED' }
