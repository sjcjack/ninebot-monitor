@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PATH=%~dp0Runtime;%~dp0Runtime\Scripts;%PATH%"
rem Login diagnostics - prints every step and the raw server response
"%~dp0Runtime\python.exe" "%~dp0diag_login.py"
