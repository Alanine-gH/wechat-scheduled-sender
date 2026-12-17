$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$CppDir = $PSScriptRoot
$BuildDir = Join-Path $CppDir "build"
New-Item -ItemType Directory -Force -Path $BuildDir | Out-Null

Set-Location $CppDir

$VcVars = "C:\Program Files\Microsoft Visual Studio\2022\Professional\VC\Auxiliary\Build\vcvars64.bat"
if (-not (Test-Path $VcVars)) {
    throw "vcvars64.bat not found at $VcVars"
}

$SqliteC = "third_party\sqlite\sqlite-amalgamation-3470200\sqlite3.c"
$SqliteObj = "build\sqlite3.obj"
$MainCpp = "src\webview_main.cpp"
$OutExe = "build\WeChatSender.exe"
$WebView2Lib = "third_party\webview2\build\native\x64\WebView2LoaderStatic.lib"

$Cmd = @"
@echo off
call "$VcVars" >nul
if not exist "$SqliteObj" (
    echo [1/3] Compiling sqlite3.c...
    cl /nologo /c /O2 /MT /DSQLITE_ENABLE_DESERIALIZE /Fo"$SqliteObj" "$SqliteC"
    if errorlevel 1 exit /b 1
)
echo [2/3] Compiling app.rc...
rc /nologo /fo"build\app.res" "app.rc"
if errorlevel 1 exit /b 1
echo [3/3] Compiling WeChatSender.exe (C++20 + WebView2)...
cl /nologo /std:c++20 /EHsc /O2 /MT /utf-8 /DUNICODE /D_UNICODE /DNOMINMAX /DWIN32_LEAN_AND_MEAN ^
   /I"src" /I"third_party\json" /I"third_party\sqlite\sqlite-amalgamation-3470200" /I"third_party\webview2\build\native\include" ^
   "$MainCpp" "$SqliteObj" "$WebView2Lib" "build\app.res" ^
   /Fe"$OutExe" /Fo"build\webview_main.obj" ^
   /link /SUBSYSTEM:WINDOWS user32.lib gdi32.lib ole32.lib oleaut32.lib advapi32.lib shell32.lib crypt32.lib bcrypt.lib ws2_32.lib gdiplus.lib version.lib shlwapi.lib winhttp.lib dwmapi.lib
exit /b %errorlevel%
"@

$BatPath = "build\do_build.bat"
Set-Content -Path $BatPath -Value $Cmd -Encoding ASCII

& cmd.exe /c "build\do_build.bat"
if ($LASTEXITCODE -ne 0) {
    throw "Build failed with exit code $LASTEXITCODE"
}

Get-Item $OutExe | Select-Object Name, Length, LastWriteTime
