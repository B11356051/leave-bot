@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在背景啟動排休小助理（不會留下黑色視窗）...
powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0run_background.ps1"
timeout /t 5 >nul
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue) { Write-Host '已啟動：http://localhost:8000/admin' } else { Write-Host '還沒啟動成功，請看 logs\server.log' }"
pause
