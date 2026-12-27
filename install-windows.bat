@echo off
setlocal EnableExtensions DisableDelayedExpansion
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

set "HAS_ARGS=0"
set "PS_ARGS="
:parse_args
if "%~1"=="" if "%1"=="" goto :run_ps
set "HAS_ARGS=1"
set "CUR=%~1"
setlocal EnableDelayedExpansion
if defined CUR (
    set "CUR=!CUR:"=\"!"
    for /f "delims=" %%A in ("!PS_ARGS! "!CUR!"") do (
        endlocal
        set "PS_ARGS=%%A"
    )
) else (
    for /f "delims=" %%A in ("!PS_ARGS! """) do (
        endlocal
        set "PS_ARGS=%%A"
    )
)
shift
goto :parse_args

:run_ps
setlocal EnableDelayedExpansion
"!PS_EXE!" -NoProfile -ExecutionPolicy Bypass -File "!PS_SCRIPT!"!PS_ARGS!
set "RC=!errorlevel!"
endlocal & set "RC=%RC%"

if "%HAS_ARGS%"=="0" (
    echo.
    pause
)

exit /b %RC%
