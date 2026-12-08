@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PATH=%~dp0Runtime;%~dp0Runtime\Scripts;%PATH%"

rem Full window mode: map + battery details, no floating card.
start "" "%~dp0Runtime\pythonw.exe" "%~dp0ninebot_monitor.py" --full
exit
