@echo off
rem Start the dashboard hidden under the watchdog (no window). With --phone, phones can open it too:
rem use start-background-phone.bat for that. Stop it with stop-background.bat.
cd /d "%~dp0"
set "VBS=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\GEX Levels.vbs"
if not exist ".venv\Scripts\pythonw.exe" goto novenv
if "%~1"=="" if exist "%VBS%" (
  wscript "%VBS%"
  goto opened
)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0supervisor.py" %*
:opened
timeout /t 10 /nobreak >nul
start "" http://127.0.0.1:8050
exit /b 0
:novenv
echo Run start.bat once first (it installs what the dashboard needs and logs you in to Schwab).
pause
exit /b 1
