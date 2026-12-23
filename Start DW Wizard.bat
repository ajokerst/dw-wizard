@echo off
rem DW Wizard launcher: double-click to start. The first run sets everything up.
setlocal
title DW Wizard
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" goto :have_venv
echo Creating the Python environment (first run only)...
where py >nul 2>nul
if not errorlevel 1 (
    py -3 -m venv .venv
) else (
    python -m venv .venv
)
if not exist ".venv\Scripts\python.exe" goto :no_python
:have_venv

rem Install or update the app when pyproject.toml has changed since the last install.
set "STAMP=.venv\dw-wizard-installed.txt"
set "OLD="
set "NEW="
for %%F in (pyproject.toml) do set "NEW=%%~tF %%~zF"
if exist "%STAMP%" set /p OLD=<"%STAMP%"
if "%OLD%"=="%NEW%" goto :installed
echo Installing DW Wizard and its packages...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -e ".[all]"
if errorlevel 1 goto :install_failed
>"%STAMP%" echo %NEW%
:installed

rem Build the web UI if it is missing and Node.js is available.
rem To rebuild after changing frontend\src, delete the dwwizard\web folder first.
if exist "dwwizard\web\index.html" goto :run
where npm >nul 2>nul
if errorlevel 1 goto :no_node
echo Building the web UI (first run only)...
pushd frontend
call npm install --no-audit --no-fund
call npm run build
popd
if not exist "dwwizard\web\index.html" goto :build_failed

:run
".venv\Scripts\dw-wizard.exe" %*
if errorlevel 1 goto :run_failed
goto :end

:run_failed
echo.
echo DW Wizard stopped with an error. Scroll up for the message.
goto :pause_end

:no_python
echo.
echo Python 3.11 or newer was not found. Install it from https://www.python.org/downloads/
echo (tick "Add python.exe to PATH"), then double-click this file again.
goto :pause_end

:install_failed
echo.
echo Installing the packages failed. Scroll up for the pip error.
goto :pause_end

:no_node
echo.
echo The web UI is not built and Node.js was not found.
echo Install Node.js 20 or newer from https://nodejs.org/ and run this file again.
goto :pause_end

:build_failed
echo.
echo Building the web UI failed. Scroll up for the npm error.
goto :pause_end

:pause_end
pause
:end
endlocal
