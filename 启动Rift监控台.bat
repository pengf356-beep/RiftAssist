@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PY=C:\Python314\python.exe
if not exist "%PY%" set PY=python
start "RiftAssist Monitor" /min "%PY%" "%~dp0ops\rift_monitor.py" --port 8780
