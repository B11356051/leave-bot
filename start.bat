@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist .venv (
  echo 第一次執行：建立 Python 環境並安裝套件...
  python -m venv .venv
  .venv\Scripts\python -m pip install -r requirements.txt
)
if not exist .env copy .env.example .env >nul
echo.
echo 排休小助理啟動中：http://localhost:8000
echo LINE 模擬器：http://localhost:8000/dev/chat
echo 行政後台：  http://localhost:8000/admin
echo 按 Ctrl+C 停止
echo.
.venv\Scripts\python -m uvicorn app.main:app --port 8000
