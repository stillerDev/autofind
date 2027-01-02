@echo off
setlocal
set "AUTOFIND_WEBVIEW_IDLE_MEMORY=1"
if /i "%~1"=="continue-w121" (
  call "%~dp0AutoFind-RND-Continue-W121.cmd"
) else (
  call "%~dp0AutoFind-RND.cmd"
)
