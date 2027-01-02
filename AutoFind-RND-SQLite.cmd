@echo off
setlocal
cd /d "%~dp0"
rem Isolated experimental profile: never reuse an existing AutoFind index.
set "AUTOFIND_LOCAL_SQLITE=1"
set "AUTOFIND_HOME=%~dp0.qa-rnd-sqlite-user-home"
set "PYTHON=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not exist "%PYTHON%" (
    echo App-local SQLite requires Windows x64 CPython 3.13.
    exit /b 1
)
if "%~1"=="" (
    "%PYTHON%" run.py --port 18992 --no-hotkey --no-tray
) else (
    "%PYTHON%" run.py %*
)
