@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PATH=%~dp0Runtime;%~dp0Runtime\Scripts;%PATH%"

echo ===== Python =====
"%~dp0Runtime\python.exe" --version
"%~dp0Runtime\python.exe" -c "import tkinter; print('tkinter', tkinter.TkVersion)"
"%~dp0Runtime\python.exe" -c "import ninecli; print('ninecli OK')"
"%~dp0Runtime\python.exe" -c "import PIL; print('Pillow', PIL.__version__)"

echo.
echo ===== Login token =====
if exist "%USERPROFILE%\.ninebot-monitor\ninecli-data\tokens.json" (
  echo FOUND: already logged in
) else (
  echo NOT FOUND: run the program and log in first
)

echo.
pause >nul
