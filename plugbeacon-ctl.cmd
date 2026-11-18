@echo off
rem Control PlugBeacon devices, the background service, and schedules.
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if not errorlevel 1 (
    py -3 -m plugbeacon.ctl %*
) else (
    python -m plugbeacon.ctl %*
)
