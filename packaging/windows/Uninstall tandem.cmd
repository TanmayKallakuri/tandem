@echo off
setlocal
title Uninstall tandem
if not exist "%~dp0uninstall.ps1" goto :notunzipped
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall.ps1" %*
set "code=%errorlevel%"
goto :end
:notunzipped
echo Please unzip the download first: right-click the zip file, choose "Extract All",
echo then open "Uninstall tandem" from the new folder.
set "code=1"
:end
echo.
if not defined TANDEM_SETUP_NOPAUSE pause
exit /b %code%
