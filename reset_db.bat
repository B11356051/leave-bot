@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 這會刪除所有申請與綁定，重新建立模擬資料。
pause
.venv\Scripts\python -c "from app import db; db.init_db(reset=True); print('已重設資料庫')"
pause
