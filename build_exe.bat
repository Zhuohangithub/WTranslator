@echo off
cd /d "%~dp0"
set "PYTHONPATH="
set "PY_EXE=%USERPROFILE%\miniforge3\envs\main\python.exe"
if not exist "%PY_EXE%" set "PY_EXE=python"
"%PY_EXE%" -m pip install -r requirements.txt pyinstaller
if errorlevel 1 exit /b 1
"%PY_EXE%" build_release.py
if errorlevel 1 exit /b 1
echo Package verified. Run install.bat in the packaged folder to create a shortcut.
pause
