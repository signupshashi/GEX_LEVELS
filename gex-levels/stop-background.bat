@echo off
rem Stops the background dashboard cleanly (the watchdog exits too instead of restarting it).
powershell -NoProfile -Command "try { Invoke-WebRequest -UseBasicParsing -Method POST -TimeoutSec 5 http://127.0.0.1:8050/api/ops/stop | Out-Null; 'Stopped.' } catch { 'It was not running.' }"
timeout /t 3 /nobreak >nul
