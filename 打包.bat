@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [1/2] 编译 C++20 原生程序 WeChatSender.exe...
powershell -ExecutionPolicy Bypass -File "cpp\build.ps1"
if errorlevel 1 exit /b 1

set "NSIS=%LOCALAPPDATA%\electron-builder\Cache\nsis-3.0.4.1\nsis-3.0.4.1-1mx3n\makensis.exe"
if not exist "%NSIS%" set "NSIS=makensis.exe"
if not exist "dist" mkdir "dist"

echo [2/2] 打包 Windows x64 安装包...
"%NSIS%" /INPUTCHARSET UTF8 /V2 "cpp\installer.nsi"
if errorlevel 1 exit /b 1
echo 打包完成: dist\WeChatSender-Setup-3.0.0-beta-x64.exe
