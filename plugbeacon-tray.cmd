@echo off
rem Run the PlugBeacon tray indicator without the main window.
rem The GUI creates its own tray icon; use this only if you want tray control
rem without keeping the window open.
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if not errorlevel 1 (
    py -3 -m plugbeacon.tray %*
) else (
    python -m plugbeacon.tray %*
)
