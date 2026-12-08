Unicode True
!include "MUI2.nsh"
!include "nsDialogs.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"

!define APP_NAME "qprep"
!define APP_VERSION "1.0.0"
!define SOURCE_DIR "/home/saeed/qprep/dist/qprep-portable-win64"
!define OUT_FILE "/home/saeed/qprep/dist/qprep-setup-win64.exe"

Name "qprep"
OutFile "${OUT_FILE}"
InstallDir "$LOCALAPPDATA\Programs\qprep"
InstallDirRegKey HKCU "Software\qprep" "InstallDir"
RequestExecutionLevel user
SetCompressor zlib

VIProductVersion "1.0.0.0"
VIAddVersionKey "ProductName" "qprep"
VIAddVersionKey "FileDescription" "qprep - Persian exam preparation"
VIAddVersionKey "FileVersion" "1.0.0.0"
VIAddVersionKey "ProductVersion" "1.0.0.0"
VIAddVersionKey "LegalCopyright" "qprep"

!define MUI_ABORTWARNING
!insertmacro MUI_PAGE_WELCOME
Page custom ApiPageCreate ApiPageLeave
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\start.bat"
!define MUI_FINISHPAGE_RUN_TEXT "اجرای qprep همین حالا"
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "Farsi"

Var ApiKey
Var ApiKeyInput
Var ApiBase
Var ApiBaseInput

Function ApiPageCreate
  !insertmacro MUI_HEADER_TEXT "کلید AvalAI" "برای پردازش PDFها به کلید اتصال نیاز دارید"
  nsDialogs::Create 1018
  Pop $0
  ${If} $0 == error
    Abort
  ${EndIf}

  ${NSD_CreateLabel} 0 0 100% 26u "برای اینکه برنامه بتواند PDFها را پردازش کند، کلید API سرویس AvalAI را وارد کنید. اگر الان ندارید، این فیلد را خالی بگذارید و بعداً فایل api.txt را کنار start.bat در پوشهٔ نصب بسازید."
  Pop $0

  ${NSD_CreateLabel} 0 34u 100% 12u "کلید API (apikey):"
  Pop $0
  ${NSD_CreateText} 0 48u 100% 14u "$ApiKey"
  Pop $ApiKeyInput

  ${NSD_CreateLabel} 0 72u 100% 12u "آدرس سرویس (baseURL):"
  Pop $0
  ${NSD_CreateText} 0 86u 100% 14u "https://api.avalai.ir/v1"
  Pop $ApiBaseInput

  nsDialogs::Show
FunctionEnd

Function ApiPageLeave
  ${NSD_GetText} $ApiKeyInput $ApiKey
  ${NSD_GetText} $ApiBaseInput $ApiBase
  ${If} $ApiBase == ""
    StrCpy $ApiBase "https://api.avalai.ir/v1"
  ${EndIf}
FunctionEnd

Section "qprep" SecMain
  SetOutPath "$INSTDIR"
  File /r "${SOURCE_DIR}/*"
  File "/home/saeed/qprep/installer/README-install.txt"

  ${If} $ApiKey != ""
    FileOpen $0 "$INSTDIR\api.txt" w
    FileWrite $0 "provider: avalai$\r$\n$\r$\n"
    FileWrite $0 "    $\"apikey$\" = $\"$ApiKey$\"$\r$\n"
    FileWrite $0 "    $\"baseURL$\": $\"$ApiBase$\"$\r$\n"
    FileWrite $0 "    $\"VLM_Models$\": {$\r$\n"
    FileWrite $0 "        $\"qwen3.8-flash$\": {$\"name$\": $\"Qwen3.8-flash$\"},$\r$\n"
    FileWrite $0 "        $\"deepseek-v4.1-flash$\": {$\"name$\": $\"Deepseek-v4.1-flash$\"},$\r$\n"
    FileWrite $0 "        $\"glm-5.3-flash$\": {$\"name$\": $\"GLM-5.3-flash$\"}$\r$\n"
    FileWrite $0 "    }$\r$\n"
    FileClose $0
  ${EndIf}

  WriteUninstaller "$INSTDIR\uninstall.exe"

  CreateDirectory "$SMPROGRAMS\qprep"
  CreateShortcut "$SMPROGRAMS\qprep\qprep.lnk" "$INSTDIR\start.bat" "" "$INSTDIR\python\python.exe" 0
  CreateShortcut "$SMPROGRAMS\qprep\Uninstall qprep.lnk" "$INSTDIR\uninstall.exe"
  CreateShortcut "$DESKTOP\qprep.lnk" "$INSTDIR\start.bat" "" "$INSTDIR\python\python.exe" 0

  WriteRegStr HKCU "Software\qprep" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\qprep" "DisplayName" "qprep"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\qprep" "DisplayVersion" "${APP_VERSION}"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\qprep" "Publisher" "qprep"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\qprep" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\qprep" "UninstallString" "$\"$INSTDIR\uninstall.exe$\""
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\qprep" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\qprep" "NoRepair" 1
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\qprep" "EstimatedSize" $0
SectionEnd

Section "Uninstall"
  Delete "$DESKTOP\qprep.lnk"
  Delete "$SMPROGRAMS\qprep\qprep.lnk"
  Delete "$SMPROGRAMS\qprep\Uninstall qprep.lnk"
  RMDir "$SMPROGRAMS\qprep"

  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\qprep"
  DeleteRegKey HKCU "Software\qprep"

  MessageBox MB_YESNO|MB_ICONQUESTION "آیا سوابق پردازش‌شده (پوشهٔ prep) هم حذف شوند؟" IDNO keep_prep
  RMDir /r "$INSTDIR"
  Goto uninstall_done

  keep_prep:
    Delete "$INSTDIR\*.py"
    Delete "$INSTDIR\*.bat"
    Delete "$INSTDIR\*.md"
    Delete "$INSTDIR\*.txt"
    Delete "$INSTDIR\api.txt"
    Delete "$INSTDIR\uninstall.exe"
    RMDir /r "$INSTDIR\python"
    RMDir /r "$INSTDIR\node"
    RMDir /r "$INSTDIR\static"
    RMDir /r "$INSTDIR\tools"
    RMDir "$INSTDIR"

  uninstall_done:
SectionEnd
