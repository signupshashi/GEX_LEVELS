@echo off
rem Run the dashboard hidden in the background WITH phone access (home Wi-Fi, or anywhere with Tailscale).
rem The PC stays awake while it runs; the screen can still turn off.
cd /d "%~dp0"
powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing -Method POST -TimeoutSec 5 http://127.0.0.1:8050/api/ops/stop | Out-Null; 'Stopped the copy that was running.' } catch { }"
timeout /t 5 /nobreak >nul
call "%~dp0start-background.bat" --phone
echo.
echo Running in the background with phone access.
echo On this PC, click the "Phone" button in the dashboard and scan the QR code with your phone.
echo If Windows asks about the firewall, tick "Private networks" only and click Allow.
pause
