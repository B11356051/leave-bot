@echo off
chcp 65001 >nul
echo 正在關閉排休小助理（伺服器和 ngrok）...
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force }; Get-Process ngrok -ErrorAction SilentlyContinue | Stop-Process -Force"
echo 已關閉。要再開啟請雙擊 start_background.bat
pause
