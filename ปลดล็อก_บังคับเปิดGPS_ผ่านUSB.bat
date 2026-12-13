@echo off
chcp 65001 >nul
cd /d "%~dp0"
start "" "C:\Users\PC\AppData\Local\hermes\hermes-agent\venv\Scripts\pythonw.exe" "%~dp0usb_gps_unlocker_ui.py"
exit /b 0
