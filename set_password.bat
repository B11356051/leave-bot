@echo off
chcp 65001 >nul
cd /d "%~dp0"
.venv\Scripts\python set_password.py
if errorlevel 1 goto end
echo 正在重新啟動排休小助理，讓設定生效...
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force }"
timeout /t 2 >nul
powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%~dp0run_background.ps1"
echo 完成！請用新密碼重新登入後台。
:end
pause
