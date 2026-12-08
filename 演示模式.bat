@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PATH=%~dp0Runtime;%~dp0Runtime\Scripts;%PATH%"

rem Demo mode: no account needed, shows the UI with fake data.
echo [Demo] Starting with sample data, no login required...
"%~dp0Runtime\python.exe" "%~dp0ninebot_monitor.py" --demo
echo.
echo Program exited. Press any key to close.
pause >nul
