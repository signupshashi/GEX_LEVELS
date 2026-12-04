@echo off
setlocal
cd /d "%~dp0"
rem Makes the dashboard start by itself, hidden, every time you log in to Windows (with the watchdog).
if not exist config.json goto noconfig
if not exist schwab_token.json goto nologin
if not exist .venv (
  echo Setting up Python packages...
  py -3 -m venv .venv 2>nul || python -m venv .venv
)
call .venv\Scripts\activate.bat
python -m pip install -q -r requirements.txt
if not exist ".venv\Scripts\pythonw.exe" goto nopythonw
set "APPDIR=%~dp0"
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "VBS=%STARTUP%\GEX Levels.vbs"
> "%VBS%" echo Set sh = CreateObject("WScript.Shell")
>> "%VBS%" echo sh.CurrentDirectory = "%APPDIR%"
>> "%VBS%" echo sh.Run """%APPDIR%.venv\Scripts\pythonw.exe"" ""%APPDIR%supervisor.py"" %*", 0, False
if not exist "%VBS%" goto failed
echo.
echo Installed. The dashboard now starts by itself, hidden, when you log in to Windows.
if "%~1"=="--phone" echo Phone access is on: phones can open it (see the Phone button). The PC stays awake.
echo Starting it now in the background...
powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing -Method POST -TimeoutSec 5 http://127.0.0.1:8050/api/ops/stop | Out-Null; 'Stopped the copy that was running.' } catch { }"
timeout /t 5 /nobreak >nul
wscript "%VBS%"
timeout /t 10 /nobreak >nul
start "" http://127.0.0.1:8050
echo.
echo Open it any time with open-dashboard.bat (or bookmark http://127.0.0.1:8050).
echo Stop it with stop-background.bat. Undo all of this with remove-autostart.bat.
pause
exit /b 0

:noconfig
echo config.json not found. Set up the app first - see README.txt - then run this again.
pause
exit /b 1
:nologin
echo Log in to Schwab once first: run start.bat, log in, close that window, then run this again.
pause
exit /b 1
:nopythonw
echo pythonw.exe was not found in .venv\Scripts - the Python install looks incomplete.
pause
exit /b 1
:failed
echo Could not write to your Windows Startup folder: %STARTUP%
pause
exit /b 1
