"""讀取 .env 設定。"""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

DB_PATH = Path(os.getenv("LEAVE_DB") or ROOT / "data" / "leave.db")  # LEAVE_DB：測試時改用另一個資料庫
UPLOAD_DIR = ROOT / "data" / "uploads"
RULES_PATH = ROOT / "data" / "rules.md"
DB_PATH.parent.mkdir(exist_ok=True)
UPLOAD_DIR.mkdir(exist_ok=True)
# 資料庫每天自動備份的位置，保留最近幾天
BACKUP_DIR = Path(os.getenv("BACKUP_DIR") or ROOT / "backups")
BACKUP_KEEP_DAYS = int(os.getenv("BACKUP_KEEP_DAYS", "30"))

# 對外網址（LINE 要能連到）：例如 https://xxxx.ngrok-free.app
BASE_URL = os.getenv("BASE_URL", "http://localhost:8000").rstrip("/")

LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
LINE_ENABLED = bool(LINE_CHANNEL_SECRET and LINE_CHANNEL_ACCESS_TOKEN)
# 行政人員專用的 LINE 官方帳號（另一個 Messaging API channel），Webhook 設成 /callback/admin
ADMIN_LINE_CHANNEL_SECRET = os.getenv("ADMIN_LINE_CHANNEL_SECRET", "")
ADMIN_LINE_CHANNEL_ACCESS_TOKEN = os.getenv("ADMIN_LINE_CHANNEL_ACCESS_TOKEN", "")
ADMIN_LINE_ENABLED = bool(ADMIN_LINE_CHANNEL_SECRET and ADMIN_LINE_CHANNEL_ACCESS_TOKEN)

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin1234")
SECRET_KEY = os.getenv("SECRET_KEY", "change-me-please")

# AI：使用本機的 Ollama（免費、資料不離開電腦）。Ollama 沒開時，系統自動改用關鍵字模式
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3:4b-instruct")
AI_DISABLED = os.getenv("AI_DISABLED", "0") == "1"
# 1 = 由 AI 把程式的結果講成人話（會多花幾秒）；0 = 直接用程式的標準回覆
AI_PHRASE = os.getenv("AI_PHRASE", "1") == "1"

# AI 主動提醒：1 =「很久沒休假」的提醒由 AI 直接發送（低風險，只是關心）；0 = 全部都要行政人員確認
# 「人力不足：請你改期」牽涉別人的權益，一律要行政人員確認
PROACTIVE_AUTO_SEND = os.getenv("PROACTIVE_AUTO_SEND", "1") == "1"
PROACTIVE_AUTO_MAX_PER_DAY = int(os.getenv("PROACTIVE_AUTO_MAX_PER_DAY", "3"))  # AI 每天最多自己發幾則
# 交接截止：行政人員按過「已關心」後，放假前 N 小時還沒交接，系統自動取消這次休假
LEAVE_START_TIME = os.getenv("LEAVE_START_TIME", "08:00")        # 休假第一天幾點放假
RETURN_TIME = os.getenv("RETURN_TIME", "21:00")                   # 休假最後一天幾點前返營
HANDOVER_CANCEL_HOURS = int(os.getenv("HANDOVER_CANCEL_HOURS", "4"))
FINAL_WARN_TIME = os.getenv("FINAL_WARN_TIME", "21:00")          # 休假前一天幾點發「最後提醒」
DIGEST_TIME = os.getenv("DIGEST_TIME", "07:30")                  # 每天幾點推播待辦摘要給行政人員

# 開發模式：開啟網頁版 LINE 模擬器 /dev/chat
DEV_MODE = os.getenv("DEV_MODE", "1") == "1"
