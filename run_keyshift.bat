@echo off
setlocal
cd /d "%~dp0src"
start "" "%~dp0.venv\Scripts\pythonw.exe" -m keyshift
endlocal
