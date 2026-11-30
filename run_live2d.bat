@echo off
setlocal
pushd "%~dp0" || exit /b 1
holodori-l2d %*
set "_holodori_status=%errorlevel%"
popd
pause
exit /b %_holodori_status%
