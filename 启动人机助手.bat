@echo off
chcp 65001 >nul
:: Auto-request Administrator elevation so Win32 SendInput can talk to elevated League of Legends.exe
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath 'pythonw.exe' -ArgumentList '\"%~dp0gui.py\"' -WorkingDirectory '%~dp0' -Verb RunAs"
    exit /b
)
start "" pythonw.exe "%~dp0gui.py"
