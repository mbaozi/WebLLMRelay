@echo off
title WebLLMRelay WebUI
rem =========================================================
rem  WebLLMRelay launcher
rem  - Already running: open page, then exit
rem  - Not running: start service + open page, keep window open
rem    (closing this window stops the service)
rem  Python: use bundled python\python.exe if present, else system python
rem =========================================================
cd /d "%~dp0"

set "URL=http://127.0.0.1:8787"

rem ---- pick python (bundled preferred) ----
if exist "%~dp0python\python.exe" (
    set "PY=%~dp0python\python.exe"
) else (
    set "PY=python"
)

rem ---- check if service is already running ----
netstat -ano 2>nul | findstr ":8787" | findstr "LISTENING" >nul
if %errorlevel%==0 (
    echo WebLLMRelay is already running, opening page...
    start "" "%URL%"
    exit /b 0
)

echo Starting WebLLMRelay WebUI (%URL%) ...
echo Keep this window open while the service is running.
echo Closing this window will stop the service.

rem open page after 3s (let server boot), via detached subprocess
start "" /min powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 3; Start-Process '%URL%'"

rem run server in foreground (NO_COLOR avoids ANSI garble)
set "NO_COLOR=1"
"%PY%" -m webllmrelay.webui_server --port 8787
pause
