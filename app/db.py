"""SQLite 資料庫：建立資料表與模擬資料（全部為虛構，非真實國軍資料）。"""
import sqlite3
from contextlib import contextmanager
from datetime import date, timedelta

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS units (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    min_on_duty INTEGER NOT NULL          -- 模擬的最低留守人數
);
CREATE TABLE IF NOT EXISTS soldiers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    rank TEXT NOT NULL,
    role TEXT NOT NULL,
    unit_id INTEGER NOT NULL REFERENCES units(id),
    line_user_id TEXT UNIQUE,             -- 綁定後的 LINE userId
    bind_code TEXT,                       -- 行政人員產生的一次性綁定碼
    bind_code_expires TEXT,
    self_registered INTEGER NOT NULL DEFAULT 0,  -- 1＝官兵在 LINE 輸入「新增人員」自己加入
    registered_at TEXT,
    adjust_count INTEGER NOT NULL DEFAULT 0  -- 被要求調整休假的次數（公平性用）
);
CREATE TABLE IF NOT EXISTS leave_balances (
    soldier_id INTEGER NOT NULL REFERENCES soldiers(id),
    leave_type TEXT NOT NULL,
    days_left INTEGER NOT NULL,
    PRIMARY KEY (soldier_id, leave_type)
);
CREATE TABLE IF NOT EXISTS leave_requests (
    id INTEGER PRIMARY KEY,
    soldier_id INTEGER NOT NULL REFERENCES soldiers(id),
    leave_type TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    days INTEGER NOT NULL,
    status TEXT NOT NULL,                 -- 草稿/待審核/審核中/退回補件/已核准/已駁回/已取消
    reason TEXT,                          -- 事由：只在網頁表單填寫，不經過 LINE 與 AI
    attachment TEXT,                      -- 證明文件檔名
    form_token TEXT UNIQUE,
    admin_note TEXT,
    deputy_id INTEGER REFERENCES soldiers(id),   -- 代理人（行政人員指定）
    handover_done INTEGER NOT NULL DEFAULT 0,    -- 使用者回報已完成交接
    reminded_handover INTEGER NOT NULL DEFAULT 0,
    reminded_start INTEGER NOT NULL DEFAULT 0,
    reminded_return INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS request_events (     -- 申請的狀態變化紀錄（算成效指標用）
    id INTEGER PRIMARY KEY,
    request_id INTEGER NOT NULL,
    action TEXT NOT NULL,                 -- 送出/審核中/核准/駁回/退回補件/請他改期/取消/換休
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS swaps (              -- 換休
    id INTEGER PRIMARY KEY,
    requester_id INTEGER NOT NULL REFERENCES soldiers(id),
    requester_request_id INTEGER NOT NULL REFERENCES leave_requests(id),
    target_id INTEGER NOT NULL REFERENCES soldiers(id),
    target_request_id INTEGER NOT NULL REFERENCES leave_requests(id),
    status TEXT NOT NULL,                 -- 待對方同意/對方拒絕/待主管核准/已完成/已駁回/已取消
    admin_note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS announcements (      -- 颱風與突發狀況公告
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    source TEXT,                          -- 官方公告來源（網址或單位）
    unit_id INTEGER,                      -- NULL＝全部單位
    sent_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS inquiries (          -- AI 無法確定時，轉給行政人員的問題
    id INTEGER PRIMARY KEY,
    soldier_id INTEGER NOT NULL REFERENCES soldiers(id),
    question TEXT NOT NULL,
    answer TEXT,
    status TEXT NOT NULL DEFAULT '待回覆',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    answered_at TEXT
);
CREATE TABLE IF NOT EXISTS interactions (       -- 每則對話的紀錄（只記功能與耗時，不記內容）
    id INTEGER PRIMARY KEY,
    soldier_id INTEGER,
    function TEXT NOT NULL,
    latency_ms INTEGER NOT NULL,
    mode TEXT NOT NULL,                   -- ai / keyword
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS admin_alerts (       -- 給行政人員的待辦提醒（例如還沒指定代理人）
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    ref_id INTEGER,
    done INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (kind, ref_id)
);
CREATE TABLE IF NOT EXISTS ai_suggestions (     -- 後台 AI 助手的建議（算「採納率」用）
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                   -- review / plan / inquiry
    ref_id INTEGER,
    recommendation TEXT,
    text TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS proactive_alerts (   -- AI 主動提醒（「人力不足」由行政人員確認；「很久沒休」可由 AI 直接發送）
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                   -- shortage：請某人改期 / unused：提醒安排休假
    soldier_id INTEGER NOT NULL REFERENCES soldiers(id),
    request_id INTEGER,
    new_start TEXT,
    new_end TEXT,
    leave_type TEXT,
    situation TEXT NOT NULL,              -- 程式找到的情況
    reason TEXT,                          -- AI 的判斷理由
    message TEXT NOT NULL,                -- AI 擬好的 LINE 訊息
    source TEXT,                          -- ai / rule
    status TEXT NOT NULL DEFAULT '待確認',  -- 待確認 / 已發送 / 已略過
    dedupe_key TEXT UNIQUE,
    reply TEXT,                           -- 官兵的回覆：好 / 不用
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    decided_at TEXT,
    sent_by TEXT                          -- admin：行政人員確認發送 / ai：AI 自動發送
);
CREATE TABLE IF NOT EXISTS register_links (  -- 「新增人員」表單連結（只給要求的那個 LINE 帳號，30 分鐘有效、用一次就失效）
    token TEXT PRIMARY KEY,
    line_user_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    used_at TEXT
);
CREATE TABLE IF NOT EXISTS quota_changes (   -- 榮譽假／慰勞假天數被行政人員修改的紀錄
    id INTEGER PRIMARY KEY,
    soldier_id INTEGER NOT NULL REFERENCES soldiers(id),
    leave_type TEXT NOT NULL,
    old_days INTEGER NOT NULL,
    new_days INTEGER NOT NULL,
    reason TEXT,
    changed_by TEXT,
    dispute_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS quota_disputes (  -- 官兵對自己假期天數的疑問：先給行政人員，被駁回可再轉給主管
    id INTEGER PRIMARY KEY,
    soldier_id INTEGER NOT NULL REFERENCES soldiers(id),
    question TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '待行政人員處理',  -- 待行政人員處理／行政人員駁回／待主管處理／已調整／主管駁回
    admin_reply TEXT, admin_by TEXT, admin_at TEXT,
    escalate_note TEXT, escalated_at TEXT,
    sup_reply TEXT, sup_by TEXT, sup_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS quota_links (     -- 「假期疑問」頁面連結（只給本人，30 分鐘有效）
    token TEXT PRIMARY KEY,
    soldier_id INTEGER NOT NULL REFERENCES soldiers(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS bind_failures (   -- 綁定碼猜錯的紀錄（防止有人一直猜）
    line_user_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS admins (          -- 行政人員帳號（每個人各自一組，紀錄上會寫是誰做的）
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    pw_hash TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_by TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS admin_notifications (  -- 發給行政人員 LINE 的通知紀錄
    id INTEGER PRIMARY KEY,
    message TEXT NOT NULL,
    sent_to INTEGER NOT NULL DEFAULT 0,  -- 推播給幾位已綁定 LINE 的行政人員
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS heartbeat (       -- 系統最後一次正常運作的時間（每 10 分鐘更新）
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS downtimes (       -- 系統停擺紀錄（電腦睡眠、關機、斷網、程式沒在跑）
    id INTEGER PRIMARY KEY,
    start_at TEXT NOT NULL,
    end_at TEXT NOT NULL,
    minutes INTEGER NOT NULL,
    notified INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS person_changes (  -- 人員姓名、階級、職務被行政人員修改的紀錄
    id INTEGER PRIMARY KEY,
    soldier_id INTEGER NOT NULL REFERENCES soldiers(id),
    field TEXT NOT NULL,                  -- 姓名／階級／職務
    old_value TEXT,
    new_value TEXT,
    changed_by TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS holidays (        -- 國定假日（依人事行政總處辦公日曆表，主管可以增刪）
    day TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    added_by TEXT
);
CREATE TABLE IF NOT EXISTS ai_checks (       -- AI 每次判斷或寫的文字有沒有通過程式檢查（統計儀表板用，不記內容）
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,                   -- intent：判斷意圖 / phrase：回給官兵的文字 / proactive：主動提醒 / copilot：後台助手
    passed INTEGER NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS jobs_done (       -- 每天只做一次的工作（例如早上的待辦摘要）
    name TEXT NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (name, day)
);
CREATE TABLE IF NOT EXISTS notifications (   -- 發給使用者的通知紀錄（沒設定 LINE 時可在模擬器看到）
    id INTEGER PRIMARY KEY,
    soldier_id INTEGER NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
"""

# 舊版資料庫缺少的欄位，啟動時自動補上
MIGRATIONS = {
    "leave_requests": {
        "deputy_id": "INTEGER",
        "handover_done": "INTEGER NOT NULL DEFAULT 0",
        "reminded_handover": "INTEGER NOT NULL DEFAULT 0",
        "reminded_start": "INTEGER NOT NULL DEFAULT 0",
        "reminded_return": "INTEGER NOT NULL DEFAULT 0",
        "reminded_deputy": "INTEGER NOT NULL DEFAULT 0",
        "alerted_handover": "INTEGER NOT NULL DEFAULT 0",
        "care_at": "TEXT",          # 行政人員按「已關心」的時間
        "care_note": "TEXT",
        "care_by": "TEXT",          # 哪位行政人員按的
        "returned_at": "TEXT",      # 官兵回覆「已返營」的時間
        "return_checked_at": "TEXT",  # 行政人員確認返營的時間
        "return_checked_by": "TEXT",
        "return_note": "TEXT",
        "final_warned": "INTEGER NOT NULL DEFAULT 0",  # 前一晚的最後提醒發過了
        "reminded_return_eve": "INTEGER NOT NULL DEFAULT 0",  # 收假前一天的提醒發過了
        "restore_status": "TEXT",      # 自動取消後申請恢復：待決定 / 已恢復 / 維持取消
        "restore_requested_at": "TEXT",
        "restore_by": "TEXT",
    },
    "admins": {"line_user_id": "TEXT", "bind_code": "TEXT", "bind_code_expires": "TEXT",
               "soldier_id": "INTEGER",
               "role": "TEXT NOT NULL DEFAULT '行政人員'"},  # 主管：可以新增／停用行政人員；行政人員：日常業務   # 這位行政人員本人在官兵名單裡是誰（自己的假不能自己核准）
    "request_events": {"actor": "TEXT"},   # 做這件事的行政人員（官兵或系統做的是空的）
    "proactive_alerts": {"sent_by": "TEXT", "decided_by": "TEXT"},
    "swaps": {"decided_by": "TEXT"},
    "inquiries": {"answered_by": "TEXT"},
    "announcements": {"created_by": "TEXT"},
    "quota_disputes": {"assigned_admin": "TEXT"},  # 負責的行政人員（最後修改或填寫天數的人）
    "soldiers": {"self_registered": "INTEGER NOT NULL DEFAULT 0", "registered_at": "TEXT",
                 "quota_set": "INTEGER NOT NULL DEFAULT 1"},  # 0 = 自己加入、還沒由行政人員設定榮譽假／慰勞假天數
}


def _span(start: str, end: str, name: str) -> list[tuple[str, str]]:
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    return [((s + timedelta(days=i)).isoformat(), name) for i in range((e - s).days + 1)]


# 國定假日（含補假與連假中的週末），依行政院人事行政總處公布的 115、116 年政府行政機關辦公日曆表
HOLIDAYS = [
    *_span("2026-01-01", "2026-01-01", "開國紀念日"),
    *_span("2026-02-14", "2026-02-22", "春節"),
    *_span("2026-02-27", "2026-03-01", "和平紀念日"),
    *_span("2026-04-03", "2026-04-06", "兒童節及清明節"),
    *_span("2026-05-01", "2026-05-03", "勞動節"),
    *_span("2026-06-19", "2026-06-21", "端午節"),
    *_span("2026-09-25", "2026-09-28", "中秋節及教師節"),
    *_span("2026-10-09", "2026-10-11", "國慶日"),
    *_span("2026-10-24", "2026-10-26", "臺灣光復節"),
    *_span("2026-12-25", "2026-12-27", "行憲紀念日"),
    *_span("2027-01-01", "2027-01-03", "開國紀念日"),
    *_span("2027-02-04", "2027-02-10", "春節"),
    *_span("2027-02-27", "2027-03-01", "和平紀念日"),
    *_span("2027-04-03", "2027-04-06", "兒童節及清明節"),
    *_span("2027-04-30", "2027-05-02", "勞動節"),
    *_span("2027-06-09", "2027-06-09", "端午節"),
    *_span("2027-09-15", "2027-09-15", "中秋節"),
    *_span("2027-09-28", "2027-09-28", "教師節"),
    *_span("2027-10-09", "2027-10-11", "國慶日"),
    *_span("2027-10-23", "2027-10-25", "臺灣光復節"),
    *_span("2027-12-24", "2027-12-26", "行憲紀念日"),
    *_span("2027-12-31", "2027-12-31", "開國紀念日（補假）"),
]

# 假別與每年額度（模擬）。榮譽假、慰勞假的額度因人而異，在 _seed 裡設定
SPECIAL_QUOTA = {"事假": 7, "病假": 30, "婚假": 5, "喪假": 8, "陪產假": 5}


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def transaction():
    """IMMEDIATE 交易：同時有兩人搶最後一個名額時，只有一筆能寫入。"""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init_db(reset: bool = False) -> None:
    if reset and DB_PATH.exists():
        DB_PATH.unlink()
    conn = connect()
    conn.executescript(SCHEMA)
    added = set()
    for table, cols in MIGRATIONS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, ddl in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                added.add(f"{table}.{col}")
    if "admins.role" in added:  # 第一個帳號（系統建立的小白）升為主管
        conn.execute("UPDATE admins SET role='主管' WHERE created_by='系統'")
    if "leave_requests.returned_at" in added:
        # 返營回報上線前就已經結束的休假，不列入「未回報返營」
        conn.execute("UPDATE leave_requests SET return_checked_at=datetime('now','localtime'),"
                     " return_checked_by='系統（返營回報上線前）' WHERE end_date < date('now','localtime')")
    if conn.execute("SELECT COUNT(*) FROM units").fetchone()[0] == 0:
        _seed(conn)
    if conn.execute("SELECT COUNT(*) FROM admins").fetchone()[0] == 0:
        _seed_admin(conn)
    # 換休改由主管核准
    conn.execute("UPDATE swaps SET status='待主管核准' WHERE status='待行政確認'")
    # 國定假日：第一次啟動時放入（之後主管可以在「排休月曆」增刪，不會被蓋掉）
    if not conn.execute("SELECT 1 FROM jobs_done WHERE name='seed_holidays' AND day='2026-2027'").fetchone():
        for day, name in HOLIDAYS:
            conn.execute("INSERT OR IGNORE INTO holidays (day, name, added_by) VALUES (?,?,'系統')", (day, name))
        conn.execute("INSERT INTO jobs_done (name, day) VALUES ('seed_holidays', '2026-2027')")
    # 舊資料庫補上特殊假的額度
    for sid, in conn.execute("SELECT id FROM soldiers").fetchall():
        for lt, days in SPECIAL_QUOTA.items():
            conn.execute("INSERT OR IGNORE INTO leave_balances VALUES (?,?,?)", (sid, lt, days))
    conn.close()


FIRST_ADMIN = "小白"
ADMIN_ACTIONS = ("審核中", "核准", "駁回", "退回補件", "請他改期")


def _seed_admin(conn: sqlite3.Connection) -> None:
    """第一位行政人員「小白」，密碼沿用 .env 的 ADMIN_PASSWORD；之前沒署名的行政人員紀錄都算小白的。"""
    from .auth import hash_password
    from .config import ADMIN_PASSWORD
    conn.execute("INSERT INTO admins (name, pw_hash, created_by, role) VALUES (?,?,?,'主管')",
                 (FIRST_ADMIN, hash_password(ADMIN_PASSWORD), "系統"))
    conn.execute(f"UPDATE request_events SET actor=? WHERE actor IS NULL AND (action IN ({','.join('?' * len(ADMIN_ACTIONS))})"
                 " OR action LIKE '行政人員%')", (FIRST_ADMIN, *ADMIN_ACTIONS))
    conn.execute("UPDATE leave_requests SET care_by=? WHERE care_at IS NOT NULL AND care_by IS NULL", (FIRST_ADMIN,))
    conn.execute("UPDATE proactive_alerts SET decided_by=? WHERE decided_by IS NULL AND (sent_by='admin' OR status='已略過')",
                 (FIRST_ADMIN,))
    conn.execute("UPDATE swaps SET decided_by=? WHERE decided_by IS NULL AND status IN ('已完成','已駁回')", (FIRST_ADMIN,))
    conn.execute("UPDATE inquiries SET answered_by=? WHERE answered_by IS NULL AND status='已回覆'", (FIRST_ADMIN,))
    conn.execute("UPDATE announcements SET created_by=? WHERE created_by IS NULL", (FIRST_ADMIN,))


def _seed(conn: sqlite3.Connection) -> None:
    """建立模擬資料：2 個單位、12 位虛構人員、幾筆休假紀錄。"""
    conn.execute("INSERT INTO units (id, name, min_on_duty) VALUES (1, '第一連（模擬）', 4)")
    conn.execute("INSERT INTO units (id, name, min_on_duty) VALUES (2, '第二連（模擬）', 3)")
    people = [
        # name, rank, role, unit, adjust_count
        ("王小明", "上兵", "駕駛", 1, 0),
        ("李大華", "一兵", "衛哨", 1, 2),
        ("陳志豪", "下士", "通信", 1, 1),
        ("林建宏", "中士", "班長", 1, 0),
        ("張家瑋", "上兵", "衛哨", 1, 3),
        ("黃柏翰", "一兵", "炊事", 1, 0),
        ("吳俊傑", "上兵", "駕駛", 1, 1),
        ("劉冠廷", "下士", "衛哨", 2, 0),
        ("蔡宗翰", "一兵", "通信", 2, 0),
        ("楊承恩", "上兵", "衛哨", 2, 1),
        ("許哲維", "中士", "班長", 2, 0),
        ("鄭宇軒", "一兵", "炊事", 2, 2),
    ]
    for i, (name, rank, role, unit, adj) in enumerate(people, start=1):
        conn.execute(
            "INSERT INTO soldiers (id, name, rank, role, unit_id, adjust_count) VALUES (?,?,?,?,?,?)",
            (i, name, rank, role, unit, adj),
        )
        quota = {"榮譽假": 3 + i % 4, "慰勞假": 2 + i % 3, **SPECIAL_QUOTA}
        for leave_type, days in quota.items():
            conn.execute("INSERT INTO leave_balances VALUES (?,?,?)", (i, leave_type, days))

    today = date.today()
    base = today + timedelta(days=14)
    d = lambda n, b=base: (b + timedelta(days=n)).isoformat()
    samples = [
        # 讓「今天 + 14 天」第一連人力很緊，可以展示衝突預警與排休方案
        (2, "榮譽假", d(0), d(1), "已核准"),
        (3, "慰勞假", d(0), d(0), "已核准"),
        # 黃柏翰（被調整 0 次）比張家瑋（被調整 3 次）先送出 → 兩種排休方案的結果會不同
        (6, "慰勞假", d(0), d(1), "待審核"),
        (5, "榮譽假", d(0), d(2), "待審核"),
        (8, "榮譽假", d(5), d(6), "已核准"),
        # 明天開始休假（展示休假提醒、代理人提醒）
        (4, "榮譽假", d(1, today), d(2, today), "已核准"),
        # 今天是最後一天假，今晚返營（展示返營提醒）
        (9, "慰勞假", d(-1, today), d(0, today), "已核准"),
        # 第二連的換休對象
        (10, "榮譽假", d(20), d(21), "已核准"),
    ]
    for sid, lt, s, e, st in samples:
        days = (date.fromisoformat(e) - date.fromisoformat(s)).days + 1
        cur = conn.execute(
            "INSERT INTO leave_requests (soldier_id, leave_type, start_date, end_date, days, status, reason)"
            " VALUES (?,?,?,?,?,?,?)",
            (sid, lt, s, e, days, st, "（模擬資料）"),
        )
        conn.execute("INSERT INTO request_events (request_id, action) VALUES (?, '送出')", (cur.lastrowid,))
        if st == "已核准":
            conn.execute("INSERT INTO request_events (request_id, action) VALUES (?, '核准')", (cur.lastrowid,))
