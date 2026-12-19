@echo off
setlocal DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set "WT_ROOT=%~dp0"
set "WT_VERIFY="
if /i "%~1"=="--verify-shortcut" set "WT_VERIFY=1"

if not exist "WTranslator.exe" (
    echo [ERROR] Extract the complete ZIP before running install.bat.
    exit /b 1
)

powershell.exe -NoLogo -NoProfile -NonInteractive -Command ^
  "$ErrorActionPreference='Stop'; $root=$env:WT_ROOT;" ^
  "$folder=if ($env:WT_VERIFY) { $root } else { [Environment]::GetFolderPath('Desktop') };" ^
  "$path=Join-Path $folder 'WTranslator.lnk'; $shell=New-Object -ComObject WScript.Shell;" ^
  "$s=$shell.CreateShortcut($path); $s.TargetPath=Join-Path $root 'WTranslator.exe';" ^
  "$s.IconLocation=(Join-Path $root 'app.ico')+',0'; $s.WorkingDirectory=$root;" ^
  "$s.Description='WTranslator'; $s.Save();" ^
  "if (!(Test-Path -LiteralPath $path -PathType Leaf)) { exit 1 }"
if errorlevel 1 (
    echo [ERROR] Shortcut creation failed. Run WTranslator.exe directly.
    exit /b 1
)
if defined WT_VERIFY exit /b 0

echo [OK] Desktop shortcut created: WTranslator.lnk
echo Starting WTranslator...
start "" "%~dp0WTranslator.exe"
