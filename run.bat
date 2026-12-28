@echo off
rem Start the bot. The first run installs everything and asks for the token.
chcp 65001 >nul
cd /d "%~dp0"
set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY python --version >nul 2>&1 && set "PY=python"
if not defined PY goto nopython
%PY% launch.py
pause
exit /b

:nopython
echo Python is not installed. Installing it now...
winget install --id Python.Python.3.13 -e --accept-source-agreements --accept-package-agreements
echo.
echo Close this window, then double-click run.bat again.
pause
