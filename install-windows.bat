@echo off
setlocal
chcp 65001 >nul

set "SCRIPT_DIR=%~dp0"
set "PS_SCRIPT=%SCRIPT_DIR%scripts\win_install.ps1"

if not exist "%PS_SCRIPT%" (
    echo 未找到脚本文件：scripts\win_install.ps1
    pause
    exit /b 1
)

where pwsh >nul 2>nul
if %errorlevel%==0 (
    set "PS_EXE=pwsh"
) else (
    set "PS_EXE=powershell"
)

"%PS_EXE%" -NoProfile -ExecutionPolicy Bypass -File "%PS_SCRIPT%" %*
set "RC=%errorlevel%"

if "%~1"=="" (
    echo.
    pause
)

exit /b %RC%
