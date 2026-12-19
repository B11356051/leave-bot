@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 開啟 ngrok 通道（固定網址），再啟動排休小助理
start "ngrok" ngrok http 8000 --url=https://isotope-ancient-uncoiled.ngrok-free.dev
echo LINE Webhook：https://isotope-ancient-uncoiled.ngrok-free.dev/callback
call start.bat
