@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo กำลังเริ่มระบบ ThaiFleet 24/7 Watchdog + Cloudflare Tunnel...
"C:\Users\PC\AppData\Local\hermes\hermes-agent\venv\Scripts\python.exe" host_24x7.py
pause
