Unicode True
!include "MUI2.nsh"

Name "微信群发助手 3.0.0-beta"
OutFile "..\dist\WeChatSender-Setup-3.0.0-beta-x64.exe"
InstallDir "$LOCALAPPDATA\Programs\WeChatSender"
InstallDirRegKey HKCU "Software\WeChatSender" "InstallDir"
RequestExecutionLevel user

Function .onInit
  ${If} $INSTDIR == "$LOCALAPPDATA\Programs\WeChatSender"
    ReadRegStr $0 HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\com.alanine.wechat.sender" "InstallLocation"
    ${If} $0 != ""
      StrCpy $INSTDIR "$0"
    ${ElseIf} ${FileExists} "D:\WeChatSender\WeChatSender.exe"
      StrCpy $INSTDIR "D:\WeChatSender"
    ${EndIf}
  ${EndIf}
FunctionEnd

!define MUI_ICON "app.ico"
!define MUI_UNICON "app.ico"
!define MUI_ABORTWARNING
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\WeChatSender.exe"
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "SimpChinese"

Section "MainSection" SEC01
  SetOutPath "$INSTDIR"
  ; Stop running instance if upgrading
  ExecWait 'taskkill /F /IM WeChatSender.exe /T'
  Sleep 300

  File "build\WeChatSender.exe"
  File "bin\wcs_cloak_x64.dll"
  File "..\README.md"

  SetOutPath "$INSTDIR\docs"
  File /r "..\docs\*.*"

  SetOutPath "$INSTDIR\frontend"
  File /r "..\frontend\*.*"

  WriteUninstaller "$INSTDIR\Uninstall WeChatSender.exe"
  WriteRegStr HKCU "Software\WeChatSender" "InstallDir" "$INSTDIR"
  CreateShortCut "$DESKTOP\微信群发助手.lnk" "$INSTDIR\WeChatSender.exe"
  CreateDirectory "$SMPROGRAMS\微信群发助手"
  CreateShortCut "$SMPROGRAMS\微信群发助手\微信群发助手.lnk" "$INSTDIR\WeChatSender.exe"
  CreateShortCut "$SMPROGRAMS\微信群发助手\卸载微信群发助手.lnk" "$INSTDIR\Uninstall WeChatSender.exe"
SectionEnd

Section "Uninstall"
  ExecWait 'taskkill /F /IM WeChatSender.exe /T'
  Delete "$DESKTOP\微信群发助手.lnk"
  RMDir /r "$SMPROGRAMS\微信群发助手"
  RMDir /r "$INSTDIR\frontend"
  Delete "$INSTDIR\WeChatSender.exe"
  Delete "$INSTDIR\USER_MANUAL.md"
  Delete "$INSTDIR\README.md"
  Delete "$INSTDIR\Uninstall WeChatSender.exe"
  RMDir "$INSTDIR"
SectionEnd
