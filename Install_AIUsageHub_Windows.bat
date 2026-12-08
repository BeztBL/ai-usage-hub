@echo off
chcp 65001 >nul
echo Installing AI Usage Hub for Windows...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows\install.ps1"
if errorlevel 1 (
    echo.
    echo Installation failed. Please ensure Python 3.9+ is installed.
    pause
    exit /b 1
)
