@echo off
setlocal
title Install tandem
if not exist "%~dp0install.ps1" goto :notunzipped
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
set "code=%errorlevel%"
goto :end
:notunzipped
echo Please unzip the download first: right-click the zip file, choose "Extract All",
echo then open "Install tandem" from the new folder.
set "code=1"
:end
echo.
if not defined TANDEM_SETUP_NOPAUSE pause
exit /b %code%
