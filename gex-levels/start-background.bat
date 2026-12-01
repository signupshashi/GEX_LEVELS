@echo off
cd /d "%~dp0"
rem Starts the hidden background copy now, without logging off and on.
set "VBS=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\GEX Levels.vbs"
if exist "%VBS%" (
  wscript "%VBS%"
) else (
  start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0supervisor.py"
)
timeout /t 10 /nobreak >nul
start "" http://127.0.0.1:8050
