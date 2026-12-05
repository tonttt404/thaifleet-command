@echo off
chcp 65001 >nul
cd /d "%~dp0backend"
echo ====================================================
echo   ThaiFleet Logistics & Thai OCR Command Center
echo   Dashboard: http://127.0.0.1:8095
echo ====================================================
start "" http://127.0.0.1:8095
python server.py
pause
