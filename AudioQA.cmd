@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo See docs/qa/workbench.md for setup.
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -B -X utf8 workbench.py
