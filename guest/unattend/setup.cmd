@echo off
rem winlink machine setup launcher (specialize pass, runs as SYSTEM from the answer-file stick)
if not exist C:\ProgramData\winlink mkdir C:\ProgramData\winlink
echo %DATE% %TIME% setup.cmd started from %~dp0 >> C:\ProgramData\winlink\setup.log
powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0setup.ps1" >> C:\ProgramData\winlink\setup-console.log 2>&1
echo %DATE% %TIME% setup.cmd finished, rc=%ERRORLEVEL% >> C:\ProgramData\winlink\setup.log
exit /b 0
