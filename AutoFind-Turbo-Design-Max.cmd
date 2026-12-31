@echo off
setlocal
cd /d "%~dp0"
set "AUTOFIND_HOME=%~dp0.qa-user-home"
set "AUTOFIND_NATIVE_FUZZY=1"
set "AUTOFIND_NATIVE_HASHING=1"
set "AUTOFIND_SCOPE_INDEX=1"
set "AUTOFIND_RAM_FILTER=1"
set "AUTOFIND_VECTOR_REVISION=0"
set "AUTOFIND_HEADER_SLICE=1"
set "AUTOFIND_WEIGHTED_BATCHES=1"
set "AUTOFIND_CONTENT_RECALL=1"
set "AUTOFIND_QUERY_PLAN=1"
set "AUTOFIND_GENERATION_CLOCK=1"
set "AUTOFIND_GENERATION_BATCH=1"
set "AUTOFIND_WAL_CHECKPOINT_PAGES=4096"
set "PYTHON=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if exist "%PYTHON%" goto launch
set "PYTHON=python"
:launch
"%PYTHON%" run.py --port 18981 --no-hotkey --no-tray
if errorlevel 1 pause
