@echo off
rem Launch the PlugBeacon GUI on Windows.
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if not errorlevel 1 (
    py -3 -m plugbeacon.gui %*
) else (
    python -m plugbeacon.gui %*
)
