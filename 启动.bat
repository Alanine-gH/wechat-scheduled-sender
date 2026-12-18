@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist "cpp\build\WeChatSender.exe" (
    echo 正在编译 C++20 原生引擎 WeChatSender.exe...
    powershell -ExecutionPolicy Bypass -File "cpp\build.ps1"
    if errorlevel 1 exit /b 1
)
start "" "cpp\build\WeChatSender.exe"
