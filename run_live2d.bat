@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "_holodori_python=py -3.13"
%_holodori_python% --version >nul 2>&1 || set "_holodori_python=py -3"
%_holodori_python% --version >nul 2>&1 || set "_holodori_python=python"
%_holodori_python% -m holodori_l2d %*
set "_holodori_status=%errorlevel%"
popd
pause
exit /b %_holodori_status%
