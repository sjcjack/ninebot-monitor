@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PATH=%~dp0Runtime;%~dp0Runtime\Scripts;%PATH%"

rem Launch the desktop card (floating at top-right, no console window).
start "" "%~dp0Runtime\pythonw.exe" "%~dp0ninebot_monitor.py"
exit
