@echo off
rem Run the PlugBeacon background radio + schedule service.
rem Normally started by the GUI or by plugbeacon-ctl.cmd service start.
setlocal
cd /d "%~dp0"

rem Prefer an explicit interpreter, then a project mesh environment.
set "PB_PY=%PLUGBEACON_SERVICE_PYTHON%"
if not defined PB_PY if exist "%~dp0.venv\Scripts\python.exe" set "PB_PY=%~dp0.venv\Scripts\python.exe"

if defined PB_PY (
    "%PB_PY%" -m plugbeacon.service %*
) else (
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 -m plugbeacon.service %*
    ) else (
        python -m plugbeacon.service %*
    )
)
