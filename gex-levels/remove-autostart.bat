@echo off
cd /d "%~dp0"
set "VBS=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\GEX Levels.vbs"
if exist "%VBS%" del "%VBS%"
powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing -Method POST -TimeoutSec 5 http://127.0.0.1:8050/api/ops/stop | Out-Null } catch { }"
echo Removed. The dashboard no longer starts with Windows, and the background copy was stopped.
echo You can still run it the usual way with start.bat.
pause
