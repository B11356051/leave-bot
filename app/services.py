"""業務邏輯：假期計算、人力檢查、申請、審核、換休、交接、提醒、公告、排休方案、成效指標。

重要原則：所有「有標準答案」的事情（剩幾天假、人力夠不夠、哪天可以休）都在這裡用程式算，
AI 只負責聽懂使用者的話、選擇要呼叫哪個函式，再把結果講成人話。
"""
import contextvars
import re
import secrets
import statistics
import string
from datetime import date, datetime, timedelta

from . import auth, db, line_api
from .config import BASE_URL, DIGEST_TIME, FINAL_WARN_TIME, HANDOVER_CANCEL_HOURS, LEAVE_START_TIME, RETURN_TIME

# 目前操作的行政人員（後台每個請求開始時設定），所有行政人員的動作都會記下是誰做的
ACTOR: contextvars.ContextVar[str | None] = contextvars.ContextVar("actor", default=None)


def actor() -> str | None:
    return ACTOR.get()

# 目前操作的行政人員本人在官兵名單裡是誰（行政人員也會請假，自己的假不能自己決定）
ACTOR_SOLDIER: contextvars.ContextVar[int | None] = contextvars.ContextVar("actor_soldier", default=None)
# 目前操作的行政人員的身分：主管才能新增、停用行政人員或設定他們是哪位官兵
ACTOR_ROLE: contextvars.ContextVar[str | None] = contextvars.ContextVar("actor_role", default=None)
ROLES = ("主管", "行政人員")


def _need_supervisor(msg: str = "只有主管可以管理行政人員帳號。") -> None:
    if ACTOR_ROLE.get() != "主管":
        raise ServiceError(msg)


def _forbid_self(conn, *, request_ids=(), soldier_ids=(), what: str = "申請") -> None:
    me = ACTOR_SOLDIER.get()
    if not me:
        return
    ids = set(soldier_ids)
    for rid in request_ids:
        row = conn.execute("SELECT soldier_id FROM leave_requests WHERE id=?", (rid,)).fetchone()
        if row:
            ids.add(row["soldier_id"])
    if me in ids:
        raise ServiceError(f"這是你自己的{what}，不能自己決定，請其他行政人員處理。")

LEAVE_TYPES = ("榮譽假", "慰勞假", "事假", "病假", "婚假", "喪假", "陪產假")
SPECIAL_TYPES = ("婚假", "喪假", "陪產假")
MAX_CONSECUTIVE = {"榮譽假": 3, "慰勞假": 3}
NOTICE_DAYS = {"榮譽假": 3, "慰勞假": 3, "事假": 3, "婚假": 7}  # 病假、喪假、陪產假不受限制
REASON_REQUIRED = {"事假": "事由", "喪假": "與往生者的關係"}
DOCS_REQUIRED = {
    "病假": "就醫證明（診斷證明書或掛號收據）",
    "婚假": "結婚證明（戶籍謄本或結婚書約）",
    "喪假": "訃聞或死亡證明",
    "陪產假": "子女出生證明",
}
OCCUPYING = ("待審核", "審核中", "已核准")              # 會佔用人力的狀態
RESERVING = ("待審核", "審核中", "退回補件")             # 會先預扣假期的狀態
CANCELLABLE = ("草稿", "待審核", "退回補件")
ACTIVE = ("待審核", "審核中", "已核准")


class ServiceError(Exception):
    """給使用者看的錯誤訊息。"""


def _event(conn, request_id: int, action: str) -> None:
    conn.execute("INSERT INTO request_events (request_id, action, actor) VALUES (?, ?, ?)",
                 (request_id, action, actor()))


def _alert(conn, kind: str, message: str, ref_id: int | None = None) -> None:
    conn.execute(
        "INSERT INTO admin_alerts (kind, message, ref_id) VALUES (?,?,?)"
        " ON CONFLICT(kind, ref_id) DO UPDATE SET message=excluded.message, done=0",
        (kind, message, ref_id),
    )


def _range_text(s: str, e: str, days: int | None = None) -> str:
    t = s if s == e else f"{s} ~ {e}"
    return f"{t}（{days} 天）" if days else t


# ---------- 人員與綁定 ----------

def soldier_by_line(line_user_id: str):
    conn = db.connect()
    row = conn.execute(
        "SELECT s.*, u.name AS unit_name FROM soldiers s JOIN units u ON u.id = s.unit_id"
        " WHERE line_user_id = ?",
        (line_user_id,),
    ).fetchone()
    conn.close()
    return row


def generate_bind_code(soldier_id: int) -> str:
    code = "".join(secrets.choice(string.digits) for _ in range(6))
    expires = (datetime.now() + timedelta(hours=24)).isoformat(timespec="seconds")
    with db.transaction() as conn:
        conn.execute(
            "UPDATE soldiers SET bind_code = ?, bind_code_expires = ? WHERE id = ?",
            (code, expires, soldier_id),
        )
    return code


MAX_FAILS_PER_HOUR = 5
def _too_many_fails(conn, line_user_id: str) -> bool:
    n = conn.execute("SELECT COUNT(*) FROM bind_failures WHERE line_user_id=?"
                     " AND created_at >= datetime('now','localtime','-1 hour')", (line_user_id,)).fetchone()[0]
    return n >= MAX_FAILS_PER_HOUR


REGISTER_MINUTES = 30      # 新增人員連結的有效時間
MAX_LINKS_PER_HOUR = 5


def create_register_link(line_user_id: str) -> str:
    """官兵在 LINE 輸入「新增人員」→ 產生只給這個 LINE 帳號用的表單連結（30 分鐘有效、用一次就失效）。"""
    conn = db.connect()
    try:
        if conn.execute("SELECT 1 FROM soldiers WHERE line_user_id=?", (line_user_id,)).fetchone():
            raise ServiceError("你已經加入了，不用再新增。")
        n = conn.execute("SELECT COUNT(*) FROM register_links WHERE line_user_id=?"
                         " AND created_at >= datetime('now','localtime','-1 hour')", (line_user_id,)).fetchone()[0]
        if n >= MAX_LINKS_PER_HOUR:
            raise ServiceError("要求太多次了，請 1 小時後再試。")
        token = secrets.token_urlsafe(24)
        conn.execute("INSERT INTO register_links (token, line_user_id) VALUES (?, ?)", (token, line_user_id))
    finally:
        conn.close()
    return f"{BASE_URL}/register/{token}"


def register_link(token: str):
    """還能用的新增人員連結（沒用過、30 分鐘內）。"""
    conn = db.connect()
    row = conn.execute("SELECT * FROM register_links WHERE token=? AND used_at IS NULL"
                       " AND created_at >= datetime('now','localtime',?)",
                       (token, f"-{REGISTER_MINUTES} minutes")).fetchone()
    conn.close()
    return row


def _check_person(name: str, rank: str, role: str, honor: int, comfort: int) -> tuple[str, str, str]:
    name, rank, role = name.strip(), rank.strip(), role.strip()
    if not (name and rank and role):
        raise ServiceError("姓名、階級、職務都要填。")
    if len(name) > 20 or len(rank) > 10 or len(role) > 10:
        raise ServiceError("姓名最多 20 個字，階級、職務最多 10 個字。")
    if not (0 <= honor <= 30 and 0 <= comfort <= 30):
        raise ServiceError("假期天數要在 0 到 30 天之間。")
    return name, rank, role


def _unit_key(name: str) -> str:
    """比對單位名稱用：忽略空白、大小寫、全形半形括號，「第一連」和「第一連 」算同一個。"""
    return re.sub(r"\s+", "", name).replace("(", "（").replace(")", "）").lower()


def _resolve_unit(conn, unit_id: int, unit_name: str) -> int:
    """單位可以從清單選（unit_id），也可以自己填（unit_name）。填的名稱已經存在就用原本的，不存在就新增。
    新增的單位最低留守人數先設成 0（不限制），等行政人員在後台設定。"""
    unit_name = re.sub(r"\s+", " ", unit_name or "").strip()
    if unit_name:
        if len(unit_name) > 20:
            raise ServiceError("單位名稱最多 20 個字。")
        for u in conn.execute("SELECT id, name FROM units"):
            if _unit_key(u["name"]) == _unit_key(unit_name):
                return u["id"]
        return conn.execute("INSERT INTO units (name, min_on_duty) VALUES (?, 0)", (unit_name,)).lastrowid
    if not unit_id or not conn.execute("SELECT 1 FROM units WHERE id=?", (unit_id,)).fetchone():
        raise ServiceError("請選擇單位，或在「其他」填寫你的單位名稱。")
    return unit_id


def _insert_person(conn, name, rank, role, unit_id, honor, comfort, line_user_id=None, self_registered=0,
                   unit_name: str = "", quota_set: int = 1) -> int:
    unit_id = _resolve_unit(conn, unit_id, unit_name)
    cur = conn.execute(
        "INSERT INTO soldiers (name, rank, role, unit_id, line_user_id, self_registered, registered_at, quota_set)"
        " VALUES (?,?,?,?,?,?,datetime('now','localtime'),?)",
        (name, rank, role, unit_id, line_user_id, self_registered, quota_set))
    sid = cur.lastrowid
    for lt, days in {"榮譽假": honor, "慰勞假": comfort, **db.SPECIAL_QUOTA}.items():
        conn.execute("INSERT INTO leave_balances VALUES (?,?,?)", (sid, lt, days))
    return sid


def self_register(token: str, name: str, rank: str, role: str, unit_id: int, unit_name: str = "") -> dict:
    """官兵自己填表單加入：建立人員、直接綁定他的 LINE。
    榮譽假、慰勞假天數不讓本人自己填，先設為 0，由行政人員設定。"""
    name, rank, role = _check_person(name, rank, role, 0, 0)
    with db.transaction() as conn:
        link = conn.execute("SELECT * FROM register_links WHERE token=? AND used_at IS NULL"
                            " AND created_at >= datetime('now','localtime',?)",
                            (token, f"-{REGISTER_MINUTES} minutes")).fetchone()
        if not link:
            raise ServiceError("這個連結已經用過或過期了，請回到 LINE 重新輸入「新增人員」。")
        if conn.execute("SELECT 1 FROM soldiers WHERE line_user_id=?", (link["line_user_id"],)).fetchone():
            raise ServiceError("這個 LINE 帳號已經加入了。")
        sid = _insert_person(conn, name, rank, role, unit_id, 0, 0, link["line_user_id"], 1, unit_name, quota_set=0)
        _alert(conn, "quota", f"{rank} {name} 自己加入了，請設定他的榮譽假、慰勞假天數", sid)
        conn.execute("UPDATE register_links SET used_at=datetime('now','localtime') WHERE token=?", (token,))
    return {"id": sid, "name": name, "line_user_id": link["line_user_id"]}


def add_soldier(name: str, rank: str, role: str, unit_id: int, honor: int, comfort: int, unit_name: str = "") -> int:
    """行政人員新增人員，之後用「產生綁定碼」讓本人綁定 LINE。"""
    name, rank, role = _check_person(name, rank, role, honor, comfort)
    with db.transaction() as conn:
        sid = _insert_person(conn, name, rank, role, unit_id, honor, comfort, unit_name=unit_name)
        for lt, days in zip(QUOTA_TYPES, (honor, comfort)):
            conn.execute("INSERT INTO quota_changes (soldier_id, leave_type, old_days, new_days, reason, changed_by)"
                         " VALUES (?,?,0,?,'新增人員時填寫',?)", (sid, lt, days, actor()))
        return sid


def update_person(soldier_id: int, name: str, rank: str, role: str, unit_id: int | None = None) -> str:
    """行政人員修改姓名、階級、職務、單位；每一項變動都記錄是誰改的，並通知本人。
    換單位時：還沒開始的休假跟著人走；原單位的代理人安排會清掉（代理人要同單位）；
    處理中的換休單要先處理完；原單位少了一個人，如果因此人力不足，會提醒行政人員。"""
    name, rank, role = _check_person(name, rank, role, 0, 0)
    extra, short = [], []
    with db.transaction() as conn:
        s = conn.execute("SELECT * FROM soldiers WHERE id=?", (soldier_id,)).fetchone()
        if not s:
            raise ServiceError("找不到這位人員。")
        unit_id = unit_id or s["unit_id"]
        old_unit = conn.execute("SELECT * FROM units WHERE id=?", (s["unit_id"],)).fetchone()
        new_unit = conn.execute("SELECT * FROM units WHERE id=?", (unit_id,)).fetchone()
        if not new_unit:
            raise ServiceError("找不到這個單位。")
        changes = [(f, old, new) for f, old, new in
                   (("姓名", s["name"], name), ("階級", s["rank"], rank), ("職務", s["role"], role),
                    ("單位", old_unit["name"], new_unit["name"])) if old != new]
        if not changes:
            return f"{s['name']} 的資料沒有變動。"
        if unit_id != s["unit_id"]:
            if conn.execute("SELECT 1 FROM swaps WHERE status IN ('待對方同意','待主管核准')"
                            " AND (requester_id=?1 OR target_id=?1)", (soldier_id,)).fetchone():
                raise ServiceError(f"{s['name']} 有處理中的換休單，請先到「換休」頁處理完再換單位。")
            today = date.today().isoformat()
            mine = conn.execute(f"SELECT * FROM leave_requests WHERE soldier_id=? AND status IN ({','.join('?' * len(OCCUPYING))})"
                                " AND end_date >= ?", (soldier_id, *OCCUPYING, today)).fetchall()
            cleared = conn.execute("UPDATE leave_requests SET deputy_id=NULL, reminded_deputy=0 WHERE soldier_id=?"
                                   " AND deputy_id IS NOT NULL AND end_date >= ?", (soldier_id, today)).rowcount
            covering = conn.execute(
                "SELECT r.id, r.start_date, r.end_date, o.name, r.soldier_id FROM leave_requests r JOIN soldiers o ON o.id=r.soldier_id"
                " WHERE r.deputy_id=? AND r.end_date >= ? AND r.status NOT IN ('已駁回','已取消')", (soldier_id, today)).fetchall()
            conn.execute("UPDATE leave_requests SET deputy_id=NULL, reminded_deputy=0 WHERE deputy_id=? AND end_date >= ?",
                         (soldier_id, today))
            for c in covering:
                _event(conn, c["id"], f"代理人 {s['name']} 調到{new_unit['name']}，代理人已清除")
            # 原單位少了這個人：未來 30 天裡，他原本在營、調走後留守會低於下限的日子
            before = {d: staffing_on(conn, s["unit_id"], d)["on_duty"]
                      for d in (date.today() + timedelta(days=i) for i in range(30))}
            conn.execute("UPDATE soldiers SET unit_id=? WHERE id=?", (unit_id, soldier_id))
            for d, was in before.items():
                st = staffing_on(conn, s["unit_id"], d)
                if st["on_duty"] < was and st["on_duty"] < st["min_on_duty"]:
                    short.append(d.isoformat())
            if mine:
                extra.append(f"還沒結束的 {len(mine)} 筆休假跟著調到{new_unit['name']}")
            if cleared:
                extra.append(f"他自己 {cleared} 筆休假的代理人已清除（代理人要同單位），請重新指定")
            if covering:
                extra.append(f"他原本代理的 {len(covering)} 筆休假（{'、'.join(c['name'] for c in covering)}）已清除代理人，請重新指定")
            if short:
                extra.append(f"⚠ {old_unit['name']}少了一個人，{'、'.join(short[:5])}{' 等' if len(short) > 5 else ''}"
                             f" 留守人力會低於下限（共 {len(short)} 天），請確認")
                _alert(conn, "unit_move", f"{s['name']} 調出{old_unit['name']}後，{'、'.join(short[:5])} 等 {len(short)} 天"
                       "留守人力低於下限", soldier_id)
        conn.execute("UPDATE soldiers SET name=?, rank=?, role=? WHERE id=?", (name, rank, role, soldier_id))
        for f, old, new in changes:
            conn.execute("INSERT INTO person_changes (soldier_id, field, old_value, new_value, changed_by)"
                         " VALUES (?,?,?,?,?)", (soldier_id, f, old, new, actor()))
    text = "、".join(f"{f}「{old}」改成「{new}」" for f, old, new in changes)
    notify(soldier_id, f"你的人員資料已由行政人員 {actor() or ''} 更新：{text}。有問題請直接聯絡行政人員。")
    if unit_id != s["unit_id"]:
        for c in covering:
            notify(c["soldier_id"], f"你 {_range_text(c['start_date'], c['end_date'])} 休假的代理人 {s['name']} 已調到其他單位，"
                                    "行政人員會重新幫你指定代理人。")
    return f"已更新 {name}：{text}。" + ("\n" + "；".join(extra) + "。" if extra else "")


def person_changes(limit: int = 30) -> list:
    conn = db.connect()
    rows = conn.execute(
        "SELECT c.*, s.name AS now_name FROM person_changes c JOIN soldiers s ON s.id=c.soldier_id"
        " ORDER BY c.id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return rows


def units_overview() -> list:
    """後台用：每個單位的人數與最低留守人數。"""
    conn = db.connect()
    rows = conn.execute("SELECT u.*, (SELECT COUNT(*) FROM soldiers s WHERE s.unit_id=u.id) AS headcount"
                        " FROM units u ORDER BY u.id").fetchall()
    conn.close()
    return rows


def add_unit(name: str, min_on_duty: int) -> int:
    """行政人員先建立單位並設定最低留守人數，官兵加入時就能直接從清單選。"""
    name = re.sub(r"\s+", " ", name or "").strip()
    if not name or len(name) > 20:
        raise ServiceError("單位名稱要填，最多 20 個字。")
    if not 0 <= min_on_duty <= 500:
        raise ServiceError("最低留守人數要在 0 到 500 之間。")
    with db.transaction() as conn:
        for u in conn.execute("SELECT name FROM units"):
            if _unit_key(u["name"]) == _unit_key(name):
                raise ServiceError(f"已經有「{u['name']}」這個單位了，直接修改它的最低留守人數就好。")
        return conn.execute("INSERT INTO units (name, min_on_duty) VALUES (?, ?)", (name, min_on_duty)).lastrowid


def set_unit_min(unit_id: int, min_on_duty: int) -> None:
    if not 0 <= min_on_duty <= 500:
        raise ServiceError("最低留守人數要在 0 到 500 之間。")
    with db.transaction() as conn:
        if not conn.execute("UPDATE units SET min_on_duty=? WHERE id=?", (min_on_duty, unit_id)).rowcount:
            raise ServiceError("找不到這個單位。")


def remove_soldier(soldier_id: int) -> str:
    """移除人員（例如有人亂填）。已經有休假申請、換休或問題紀錄的人不能移除，只能解除綁定。"""
    with db.transaction() as conn:
        s = conn.execute("SELECT name FROM soldiers WHERE id=?", (soldier_id,)).fetchone()
        if not s:
            raise ServiceError("找不到這個人。")
        used = conn.execute(
            "SELECT (SELECT COUNT(*) FROM leave_requests WHERE soldier_id=?1 OR deputy_id=?1)"
            " + (SELECT COUNT(*) FROM swaps WHERE requester_id=?1 OR target_id=?1)"
            " + (SELECT COUNT(*) FROM inquiries WHERE soldier_id=?1)", (soldier_id,)).fetchone()[0]
        if used:
            raise ServiceError(f"{s['name']} 已經有休假申請或其他紀錄，不能移除；可以先「解除綁定」。")
        for table in ("leave_balances", "proactive_alerts", "notifications"):
            conn.execute(f"DELETE FROM {table} WHERE soldier_id=?", (soldier_id,))
        conn.execute("DELETE FROM soldiers WHERE id=?", (soldier_id,))
    return s["name"]


def bind(line_user_id: str, code: str) -> str:
    """行政人員產生的綁定碼（舊方式，仍可使用）。"""
    code = code.strip()
    now = datetime.now().isoformat()
    with db.transaction() as conn:
        if _too_many_fails(conn, line_user_id):
            raise ServiceError("嘗試太多次了，請 1 小時後再試，或請行政人員協助。")
        row = conn.execute(
            "SELECT id, name, bind_code_expires FROM soldiers WHERE bind_code = ?", (code,)
        ).fetchone()
        if not row:
            conn.execute("INSERT INTO bind_failures (line_user_id) VALUES (?)", (line_user_id,))
        elif row["bind_code_expires"] >= now:
            conn.execute("UPDATE soldiers SET line_user_id = NULL WHERE line_user_id = ?", (line_user_id,))
            conn.execute(
                "UPDATE soldiers SET line_user_id = ?, bind_code = NULL, bind_code_expires = NULL WHERE id = ?",
                (line_user_id, row["id"]),
            )
    if not row:
        raise ServiceError("綁定碼不正確，請向行政人員確認。")
    if row["bind_code_expires"] < now:
        raise ServiceError("綁定碼已過期，請向行政人員重新索取。")
    return row["name"]


def unbind(soldier_id: int) -> None:
    with db.transaction() as conn:
        conn.execute("UPDATE soldiers SET line_user_id = NULL WHERE id = ?", (soldier_id,))


# ---------- 假期餘額 ----------

def balances(soldier_id: int) -> list[dict]:
    conn = db.connect()
    rows = conn.execute(
        "SELECT leave_type, days_left FROM leave_balances WHERE soldier_id = ?", (soldier_id,)
    ).fetchall()
    out = []
    for r in rows:
        reserved = conn.execute(
            f"SELECT COALESCE(SUM(days),0) FROM leave_requests WHERE soldier_id=? AND leave_type=?"
            f" AND status IN ({','.join('?' * len(RESERVING))})",
            (soldier_id, r["leave_type"], *RESERVING),
        ).fetchone()[0]
        out.append({
            "假別": r["leave_type"],
            "帳面餘額": r["days_left"],
            "申請中預扣": reserved,
            "可申請天數": r["days_left"] - reserved,
        })
    conn.close()
    order = {t: i for i, t in enumerate(LEAVE_TYPES)}
    return sorted(out, key=lambda x: order.get(x["假別"], 99))


# ---------- 人力檢查 ----------

def _days(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def staffing_on(conn, unit_id: int, day: date, exclude_request_id: int | None = None) -> dict:
    unit = conn.execute("SELECT * FROM units WHERE id = ?", (unit_id,)).fetchone()
    headcount = conn.execute("SELECT COUNT(*) FROM soldiers WHERE unit_id = ?", (unit_id,)).fetchone()[0]
    rows = conn.execute(
        f"SELECT r.id, r.status, r.leave_type, s.id AS soldier_id, s.name, s.adjust_count FROM leave_requests r"
        f" JOIN soldiers s ON s.id = r.soldier_id"
        f" WHERE s.unit_id = ? AND r.start_date <= ? AND r.end_date >= ?"
        f" AND r.status IN ({','.join('?' * len(OCCUPYING))}) AND r.id IS NOT ?",
        (unit_id, day.isoformat(), day.isoformat(), *OCCUPYING, exclude_request_id),
    ).fetchall()
    on_leave = [dict(r) for r in rows]
    return {
        "date": day.isoformat(),
        "headcount": headcount,
        "min_on_duty": unit["min_on_duty"],
        "on_leave": on_leave,
        "on_duty": headcount - len(on_leave),
    }


def _check_range(conn, unit_id: int, start: date, end: date, exclude_request_id=None) -> list[str]:
    """回傳：加上這一個人之後，人力會不足的日期。"""
    bad = []
    for d in _days(start, end):
        s = staffing_on(conn, unit_id, d, exclude_request_id)
        if s["on_duty"] - 1 < s["min_on_duty"]:
            bad.append(d.isoformat())
    return bad


def _own_overlap(conn, soldier_id: int, start: date, end: date, exclude_request_id=None):
    return conn.execute(
        "SELECT id FROM leave_requests WHERE soldier_id=? AND status NOT IN ('已駁回','已取消')"
        " AND start_date <= ? AND end_date >= ? AND id IS NOT ?",
        (soldier_id, end.isoformat(), start.isoformat(), exclude_request_id),
    ).fetchone()


def find_alternatives(conn, unit_id: int, length: int, near: date, count: int = 3,
                      soldier_id: int | None = None) -> list[str]:
    """在希望日期前後 21 天內，找人力足夠的連續日期。"""
    earliest = date.today() + timedelta(days=3)
    candidates = []
    for offset in range(1, 22):
        for sign in (1, -1):
            s = near + timedelta(days=offset * sign)
            if s < earliest:
                continue
            e = s + timedelta(days=length - 1)
            if soldier_id and _own_overlap(conn, soldier_id, s, e):
                continue
            if not _check_range(conn, unit_id, s, e):
                label = _range_text(s.isoformat(), e.isoformat())
                if label not in candidates:
                    candidates.append(label)
        if len(candidates) >= count:
            break
    return candidates[:count]


def _parse(d: str) -> date:
    try:
        return date.fromisoformat(d)
    except (TypeError, ValueError):
        raise ServiceError(f"日期格式不正確：{d}，請用 YYYY-MM-DD。")


def _unit_of(conn, soldier_id: int) -> int:
    return conn.execute("SELECT unit_id FROM soldiers WHERE id=?", (soldier_id,)).fetchone()[0]


def check_dates(soldier_id: int, start_date: str, end_date: str) -> dict:
    start, end = _parse(start_date), _parse(end_date)
    if end < start:
        raise ServiceError("結束日期不能早於開始日期。")
    conn = db.connect()
    unit_id = _unit_of(conn, soldier_id)
    bad = _check_range(conn, unit_id, start, end)
    result = {"日期": _range_text(start.isoformat(), end.isoformat()), "人力是否足夠": not bad}
    if bad:
        result["人力不足的日期"] = bad
        result["建議替代日期"] = find_alternatives(conn, unit_id, (end - start).days + 1, start, soldier_id=soldier_id)
    conn.close()
    return result


def _has_weekend(d: date, e: date, hol: dict | None = None) -> bool:
    """包含週末（或國定假日）：休 1 天就是週六、週日或國定假日；
    休 2 天以上要同時包含週六和週日，或包含國定假日。"""
    hol = hol or {}
    days = list(_days(d, e))
    wds = {x.weekday() for x in days}
    if any(x in hol for x in days):
        return True
    return bool(wds & {5, 6}) if d == e else {5, 6} <= wds


def suggest_dates(soldier_id: int, days: int, from_date: str | None = None, to_date: str | None = None,
                  leave_type: str = "", weekend: bool = False) -> dict:
    """假期安排建議：在使用者希望的期間內，找出人力足夠、自己也沒排假的日期。"""
    days = max(1, int(days or 1))
    start = _parse(from_date) if from_date else date.today() + timedelta(days=3)
    end = _parse(to_date) if to_date else start + timedelta(days=30)
    earliest = date.today() + timedelta(days=NOTICE_DAYS.get(leave_type, 0) if leave_type else 3)
    start = max(start, earliest)
    if end < start + timedelta(days=days - 1):
        end = start + timedelta(days=days - 1 + 14)
    conn = db.connect()
    unit_id = _unit_of(conn, soldier_id)
    hol = holiday_map(start, end, conn)
    options = []
    d = start
    while d + timedelta(days=days - 1) <= end and len(options) < 5:
        e = d + timedelta(days=days - 1)
        if (not weekend or _has_weekend(d, e, hol)) and not _own_overlap(conn, soldier_id, d, e)                 and not _check_range(conn, unit_id, d, e):
            options.append(_range_text(d.isoformat(), e.isoformat()))
            d = e + timedelta(days=1)  # 不要給重疊的建議
        else:
            d += timedelta(days=1)
    conn.close()
    out = {"想休天數": days, "搜尋期間": _range_text(start.isoformat(), end.isoformat()), "建議日期": options}
    if weekend:
        out["條件"] = "包含週末或國定假日"
    if hol:
        out["期間內的國定假日"] = [f"{k.isoformat()}（{v}）" for k, v in sorted(hol.items())]
    if leave_type:
        avail = {b["假別"]: b["可申請天數"] for b in balances(soldier_id)}
        out["假別"] = leave_type
        out["可申請天數"] = avail.get(leave_type, 0)
        if avail.get(leave_type, 0) < days:
            out["提醒"] = f"{leave_type}只剩 {avail.get(leave_type, 0)} 天，不夠休 {days} 天。"
    return out


# ---------- 申請 ----------

def validate_draft(soldier_id: int, leave_type: str, start_date: str, end_date: str) -> None:
    """只檢查、不寫入：AI 問使用者「要幫你申請嗎？」之前，先確定這筆申請送得出去。"""
    if leave_type not in LEAVE_TYPES:
        raise ServiceError(f"沒有「{leave_type}」這種假別，可選：{'、'.join(LEAVE_TYPES)}。")
    _check_draft(soldier_id, leave_type, _parse(start_date), _parse(end_date))
    conn = db.connect()
    dup = _own_overlap(conn, soldier_id, _parse(start_date), _parse(end_date))
    conn.close()
    if dup:
        raise ServiceError(f"這段日期和你的申請 #{dup['id']} 重疊了，可以先查詢或取消那一筆。")


def _check_draft(soldier_id: int, leave_type: str, start: date, end: date) -> int:
    today = date.today()
    if end < start:
        raise ServiceError("結束日期不能早於開始日期。")
    if start < today and leave_type not in ("病假", "喪假"):
        raise ServiceError("不能申請已經過去的日期。")
    days = (end - start).days + 1
    if leave_type in MAX_CONSECUTIVE and days > MAX_CONSECUTIVE[leave_type]:
        raise ServiceError(f"{leave_type}一次最多連續 {MAX_CONSECUTIVE[leave_type]} 天，你申請了 {days} 天。")
    if leave_type in NOTICE_DAYS and (start - today).days < NOTICE_DAYS[leave_type]:
        raise ServiceError(f"{leave_type}要在休假日 {NOTICE_DAYS[leave_type]} 天前提出，臨時狀況請直接聯絡行政人員。")
    avail = {b["假別"]: b["可申請天數"] for b in balances(soldier_id)}
    if avail.get(leave_type, 0) < days:
        raise ServiceError(f"{leave_type}可申請天數只剩 {avail.get(leave_type, 0)} 天，不夠申請 {days} 天。")
    return days


def create_draft(soldier_id: int, leave_type: str, start_date: str, end_date: str) -> dict:
    if leave_type not in LEAVE_TYPES:
        raise ServiceError(f"沒有「{leave_type}」這種假別，可選：{'、'.join(LEAVE_TYPES)}。")
    start, end = _parse(start_date), _parse(end_date)
    days = _check_draft(soldier_id, leave_type, start, end)

    token = secrets.token_urlsafe(16)
    with db.transaction() as conn:
        dup = _own_overlap(conn, soldier_id, start, end)
        if dup:
            raise ServiceError(f"這段日期和你的申請 #{dup['id']} 重疊了，可以先查詢或取消那一筆。")
        unit_id = _unit_of(conn, soldier_id)
        bad = _check_range(conn, unit_id, start, end)
        alts = find_alternatives(conn, unit_id, days, start, soldier_id=soldier_id) if bad else []
        cur = conn.execute(
            "INSERT INTO leave_requests (soldier_id, leave_type, start_date, end_date, days, status, form_token)"
            " VALUES (?,?,?,?,?, '草稿', ?)",
            (soldier_id, leave_type, start.isoformat(), end.isoformat(), days, token),
        )
        req_id = cur.lastrowid
    need = []
    if leave_type in REASON_REQUIRED:
        need.append(f"填寫{REASON_REQUIRED[leave_type]}")
    if leave_type in DOCS_REQUIRED:
        need.append(f"上傳{DOCS_REQUIRED[leave_type]}")
    out = {
        "申請編號": req_id,
        "假別": leave_type,
        "日期": _range_text(start.isoformat(), end.isoformat(), days),
        "狀態": "草稿（還沒送出）",
        "需要準備": "、".join(need) if need else "不需要附文件",
        "表單連結": f"{BASE_URL}/apply/{token}",
    }
    if bad:
        out["人力不足的日期"] = bad
        out["建議替代日期"] = alts
    return out


def request_on_date(soldier_id: int, day: str) -> int | None:
    """「12/18 那筆」：找本人包含這一天、還有效的申請（最新的一筆）。"""
    conn = db.connect()
    row = conn.execute(
        "SELECT id FROM leave_requests WHERE soldier_id = ? AND start_date <= ? AND end_date >= ?"
        " AND status NOT IN ('已取消', '已駁回') ORDER BY id DESC LIMIT 1",
        (soldier_id, day, day),
    ).fetchone()
    conn.close()
    return row["id"] if row else None


def my_requests(soldier_id: int, limit: int = 10) -> list[dict]:
    conn = db.connect()
    rows = conn.execute(
        "SELECT r.*, d.name AS deputy_name FROM leave_requests r LEFT JOIN soldiers d ON d.id = r.deputy_id"
        " WHERE r.soldier_id = ? ORDER BY r.id DESC LIMIT ?",
        (soldier_id, limit),
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        item = {
            "申請編號": r["id"],
            "假別": r["leave_type"],
            "日期": _range_text(r["start_date"], r["end_date"], r["days"]),
            "狀態": r["status"],
        }
        if r["admin_note"]:
            item["行政人員說明"] = r["admin_note"]
        if r["restore_status"]:  # 自動取消後申請恢復的進度
            item["行政人員說明"] = item.get("行政人員說明", "") + {
                "待決定": "；已回報交接完成、申請恢復休假，等行政人員決定",
                "已恢復": "；行政人員已恢復這筆休假",
                "維持取消": "；行政人員決定維持取消"}.get(r["restore_status"], "")
        if r["status"] == "已核准" and r["end_date"] >= date.today().isoformat():
            item["代理人"] = r["deputy_name"] or "尚未指定"
            item["交接"] = "已完成" if r["handover_done"] else "尚未完成"
        if r["status"] in ("草稿", "退回補件") and r["form_token"]:
            item["表單連結"] = f"{BASE_URL}/apply/{r['form_token']}"
        out.append(item)
    return out


def cancel_request(soldier_id: int, request_id: int) -> str:
    with db.transaction() as conn:
        r = conn.execute(
            "SELECT status FROM leave_requests WHERE id = ? AND soldier_id = ?", (request_id, soldier_id)
        ).fetchone()
        if not r:
            raise ServiceError(f"找不到你的申請 #{request_id}。")
        if r["status"] not in CANCELLABLE:
            raise ServiceError(f"申請 #{request_id} 目前是「{r['status']}」，不能自行取消，請聯絡行政人員。")
        conn.execute(
            "UPDATE leave_requests SET status='已取消', updated_at=datetime('now','localtime') WHERE id=?",
            (request_id,),
        )
        _event(conn, request_id, "取消")
    return f"申請 #{request_id} 已取消。"


# ---------- 網頁表單 ----------

def request_by_token(token: str):
    conn = db.connect()
    row = conn.execute(
        "SELECT r.*, s.name, s.rank, u.name AS unit_name FROM leave_requests r"
        " JOIN soldiers s ON s.id = r.soldier_id JOIN units u ON u.id = s.unit_id"
        " WHERE r.form_token = ?",
        (token,),
    ).fetchone()
    conn.close()
    return row


def submit_form(token: str, reason: str, attachment: str | None) -> None:
    with db.transaction() as conn:
        r = conn.execute("SELECT * FROM leave_requests WHERE form_token = ?", (token,)).fetchone()
        if not r:
            raise ServiceError("找不到這筆申請。")
        if r["status"] not in ("草稿", "退回補件"):
            raise ServiceError(f"這筆申請目前是「{r['status']}」，不能再修改。")
        attachment = attachment or r["attachment"]
        lt = r["leave_type"]
        if lt in REASON_REQUIRED and not reason.strip():
            raise ServiceError(f"{lt}必須填寫{REASON_REQUIRED[lt]}。")
        if lt in DOCS_REQUIRED and not attachment:
            raise ServiceError(f"{lt}必須上傳{DOCS_REQUIRED[lt]}，沒有上傳無法送出。")
        conn.execute(
            "UPDATE leave_requests SET reason=?, attachment=?, status='待審核',"
            " updated_at=datetime('now','localtime') WHERE id=?",
            (reason.strip() or None, attachment, r["id"]),
        )
        _event(conn, r["id"], "送出")
    notify(r["soldier_id"], f"申請 #{r['id']}（{lt} {_range_text(r['start_date'], r['end_date'])}）已送出，狀態：待審核。")


# ---------- 交接與代理 ----------

def mark_handover(soldier_id: int, request_id: int | None = None) -> str:
    """回報交接完成：休假的人或他的代理人回報都可以，回報後通知另一方。"""
    with db.transaction() as conn:
        if not request_id:
            rows = conn.execute(  # 自己的休假，或自己代理別人的休假
                "SELECT r.id, r.soldier_id, r.start_date, r.end_date, s.name FROM leave_requests r"
                " JOIN soldiers s ON s.id=r.soldier_id WHERE (r.soldier_id=?1 OR r.deputy_id=?1)"
                " AND r.status='已核准' AND r.end_date >= ?2 AND r.handover_done=0 ORDER BY r.start_date",
                (soldier_id, date.today().isoformat()),
            ).fetchall()
            cancelled = [dict(x) for x in _auto_cancelled_all(conn, soldier_id) if not x["restore_status"]]
            for x in cancelled:
                x["cancelled"] = True
            # 取消通知叫他直接回覆「交接完成」：只有一筆被自動取消的，就是在回那則通知
            rows = cancelled if len(cancelled) == 1 else [dict(x) for x in rows] + cancelled
            if not rows:
                if _auto_cancelled(conn, soldier_id):  # 已經申請過恢復：讓下面回覆目前的進度
                    request_id = _auto_cancelled(conn, soldier_id)["id"]
                else:
                    raise ServiceError("你目前沒有需要交接的休假（自己的休假，或你代理別人的休假）。")
            elif len(rows) > 1:  # 不確定是哪一筆就問，不要猜（被自動取消的那筆也要列出來）
                lines = [f"・交接完成 {x['id']}　→ " + ("你自己" if x["soldier_id"] == soldier_id else f"代理 {x['name']}")
                         + f" {_range_text(x['start_date'], x['end_date'])}"
                         + ("（已被自動取消，回報後會申請恢復）" if x.get("cancelled") else "") for x in rows]
                raise ServiceError("你有好幾筆休假要交接，請告訴我是哪一筆：\n" + "\n".join(lines))
            else:
                request_id = rows[0]["id"]
        r = conn.execute("SELECT * FROM leave_requests WHERE id=? AND (soldier_id=? OR deputy_id=?)",
                         (request_id, soldier_id, soldier_id)).fetchone()
        if not r:
            raise ServiceError(f"找不到申請 #{request_id}，或你不是這筆休假的本人或代理人。")
        restore = r["status"] == "已取消" and _auto_cancelled(conn, soldier_id, request_id) is not None
        if restore:
            if r["restore_status"]:
                return {"待決定": f"申請 #{request_id} 已經在申請恢復了，行政人員決定後會通知你。",
                        "已恢復": f"申請 #{request_id} 的休假已經恢復了。",
                        "維持取消": f"行政人員已決定申請 #{request_id} 維持取消，如有疑問請直接聯絡行政人員。"}[r["restore_status"]]
            at = datetime.now().strftime("%Y-%m-%d %H:%M")
            conn.execute("UPDATE leave_requests SET handover_done=1, restore_status='待決定', restore_requested_at=?"
                         " WHERE id=?", (at, request_id))
            names = {s["id"]: s["name"] for s in conn.execute(
                "SELECT id, name FROM soldiers WHERE id IN (?, ?)", (r["soldier_id"], r["deputy_id"] or 0))}
            who = names.get(soldier_id) if soldier_id == r["soldier_id"] else f"代理人 {names.get(soldier_id)}"
            _event(conn, request_id, f"{who} 回報交接完成，申請恢復休假")
            _alert(conn, "restore", f"申請 #{request_id}（{names.get(r['soldier_id'])}）回報交接完成，申請恢復休假", request_id)
    if restore:
        span = _range_text(r["start_date"], r["end_date"])
        warn = _restore_staffing_warning(r)
        notify_admins(exclude_soldier=r["soldier_id"], message=f"🔔 申請恢復休假 #{request_id}\n{names.get(r['soldier_id'])} {span} 的{r['leave_type']}"
                      f"因未回報交接已在 {handover_deadline(r['start_date']).strftime('%m-%d %H:%M')} 自動取消，"
                      f"{who} 在 {at[11:]} 回報交接完成，申請恢復。{warn}\n請按下方按鈕決定。",
                      quick=[(f"恢復休假 #{request_id}", f"恢復休假 {request_id}"),
                             (f"維持取消 #{request_id}", f"維持取消 {request_id}")])
        if soldier_id != r["soldier_id"]:
            notify(r["soldier_id"], f"代理人 {names.get(soldier_id)} 回報交接完成，已幫你向行政人員申請恢復 {span} 的休假。")
        return (f"這筆休假（{span}）已經在截止時間被自動取消了。已幫你把「交接完成」轉給行政人員，申請恢復休假；"
                "行政人員決定後會用 LINE 通知你。")
    with db.transaction() as conn:
        if r["status"] != "已核准":
            raise ServiceError(f"申請 #{request_id} 還沒核准，核准後再回報交接。")
        if r["handover_done"]:
            return f"申請 #{request_id} 已經回報過交接完成了。"
        conn.execute("UPDATE leave_requests SET handover_done=1 WHERE id=?", (request_id,))
        names = {s["id"]: s["name"] for s in conn.execute(
            "SELECT id, name FROM soldiers WHERE id IN (?, ?)", (r["soldier_id"], r["deputy_id"] or 0))}
        by_deputy = r["soldier_id"] != soldier_id
        who = f"代理人 {names.get(soldier_id)}" if by_deputy else names.get(soldier_id)
        _event(conn, request_id, f"{who} 回報交接完成")
        _alert(conn, "handover_done", f"申請 #{request_id} 已由{who}回報完成交接", request_id)
        conn.execute("UPDATE admin_alerts SET done=1 WHERE kind='no_handover' AND ref_id=?", (request_id,))
    span = _range_text(r["start_date"], r["end_date"])
    if by_deputy:
        notify(r["soldier_id"], f"代理人 {names.get(soldier_id)} 回報：你 {span} 休假的工作交接已完成。")
        return f"已記錄：你代理 {names.get(r['soldier_id'])}（{span}）的工作交接完成，謝謝！"
    if r["deputy_id"]:
        notify(r["deputy_id"], f"{names.get(soldier_id)} 回報：{span} 由你代理的工作交接已完成。")
    return f"已記錄：申請 #{request_id} 完成工作交接，謝謝！"


def set_deputy(request_id: int, deputy_id: int | None) -> str:
    with db.transaction() as conn:
        _forbid_self(conn, request_ids=[request_id], what="休假")
        r = conn.execute("SELECT * FROM leave_requests WHERE id=?", (request_id,)).fetchone()
        if not r:
            raise ServiceError("找不到申請。")
        if not deputy_id:
            conn.execute("UPDATE leave_requests SET deputy_id=NULL, reminded_deputy=0 WHERE id=?", (request_id,))
            _event(conn, request_id, "清除代理人")
            return "已清除代理人。"
        dep = conn.execute("SELECT * FROM soldiers WHERE id=?", (deputy_id,)).fetchone()
        if not dep or dep["id"] == r["soldier_id"]:
            raise ServiceError("代理人不正確。")
        if dep["unit_id"] != _unit_of(conn, r["soldier_id"]):
            raise ServiceError("代理人必須是同單位的人員。")
        me = conn.execute("SELECT rank FROM soldiers WHERE id=?", (r["soldier_id"],)).fetchone()
        allowed = _deputy_classes(conn, r)
        if rank_class(dep["rank"]) not in allowed:
            raise ServiceError(f"{DEPUTY_RULE}：申請人是{rank_class(me['rank'])}，{dep['name']} 是{rank_class(dep['rank'])}。")
        if _own_overlap(conn, deputy_id, _parse(r["start_date"]), _parse(r["end_date"])):
            raise ServiceError(f"{dep['name']} 在這段期間也有休假，不能當代理人。")
        soon = 0 < (_parse(r["start_date"]) - date.today()).days <= 3  # 指定通知已經提醒過交接
        conn.execute("UPDATE leave_requests SET deputy_id=?, reminded_deputy=? WHERE id=?",
                     (deputy_id, 1 if soon else 0, request_id))
        conn.execute("UPDATE admin_alerts SET done=1 WHERE kind='no_deputy' AND ref_id=?", (request_id,))
        _event(conn, request_id, f"指定代理人 {dep['name']}")
        owner = conn.execute("SELECT name FROM soldiers WHERE id=?", (r["soldier_id"],)).fetchone()["name"]
    span = _range_text(r["start_date"], r["end_date"])
    notify(r["soldier_id"], f"申請 #{request_id}（{span}）的代理人是 {dep['name']}，休假前請和他完成工作交接，完成後回覆「交接完成」。")
    notify(deputy_id, f"行政人員指定你在 {span} 代理 {owner} 的工作，請和他確認交接內容，完成後回覆「交接完成」。")
    return f"已指定 {dep['name']} 為代理人。"


def handover_deadline(start_date: str) -> datetime:
    """交接截止時間：放假時間（休假第一天 LEAVE_START_TIME）往前 HANDOVER_CANCEL_HOURS 小時。"""
    h, m = (int(x) for x in LEAVE_START_TIME.split(":"))
    start = datetime.combine(_parse(start_date), datetime.min.time()).replace(hour=h, minute=m)
    return start - timedelta(hours=HANDOVER_CANCEL_HOURS)


def mark_cared(request_id: int, note: str = "", now: datetime | None = None) -> str:
    """行政人員按「已關心」：留下紀錄，並通知本人和代理人截止時間。"""
    now = now or datetime.now()
    note = (note or "").strip()[:200]
    with db.transaction() as conn:
        _forbid_self(conn, request_ids=[request_id], what="休假")
        r = conn.execute("SELECT * FROM leave_requests WHERE id=?", (request_id,)).fetchone()
        if not r or r["status"] != "已核准":
            raise ServiceError("只有已核准的休假可以記錄關心。")
        if r["handover_done"]:
            raise ServiceError("這筆休假已經完成交接了。")
        if r["care_at"]:
            raise ServiceError(f"已經在 {r['care_at']} 記錄過關心了。")
        deadline = handover_deadline(r["start_date"])
        at = now.strftime("%Y-%m-%d %H:%M")
        conn.execute("UPDATE leave_requests SET care_at=?, care_note=?, care_by=?, final_warned=? WHERE id=?",
                     (at, note or None, actor(), 1 if now >= final_warn_time(r["start_date"]) else 0, request_id))
        _event(conn, request_id, "行政人員已關心交接" + (f"：{note}" if note else ""))
        conn.execute("UPDATE admin_alerts SET done=1 WHERE kind='no_handover' AND ref_id=?", (request_id,))
    dl = deadline.strftime("%Y-%m-%d %H:%M")
    if now >= deadline:  # 已經過了截止才關心：只留紀錄，不會自動取消
        return f"已記錄 {actor() or '行政人員'} 的關心（{at}）。已經過了交接截止時間 {dl}，系統不會自動取消這筆休假。"
    span = _range_text(r["start_date"], r["end_date"])
    warn = f"若 {dl} 前還沒回覆「交接完成」，這次休假會被自動取消，假期天數會退回。"
    notify(r["soldier_id"], f"行政人員提醒：你 {span} 的休假還沒完成工作交接。{warn}")
    if r["deputy_id"]:
        notify(r["deputy_id"], f"行政人員提醒：你代理的 {span} 休假還沒完成工作交接，請盡快和本人完成。{warn}")
    return f"已記錄 {actor() or '行政人員'} 的關心（{at}），並通知本人{'和代理人' if r['deputy_id'] else ''}：{dl} 前沒交接會自動取消休假。"


def final_warn_time(start_date: str) -> datetime:
    """最後提醒：休假前一天的 FINAL_WARN_TIME（預設 21:00，大家還醒著的時候）。"""
    h, m = (int(x) for x in FINAL_WARN_TIME.split(":"))
    return datetime.combine(_parse(start_date) - timedelta(days=1), datetime.min.time()).replace(hour=h, minute=m)


def run_final_warnings(now: datetime | None = None) -> int:
    """行政人員已關心、還沒交接：截止前一晚再提醒本人和代理人一次（每筆只一次）。"""
    now = now or datetime.now()
    conn = db.connect()
    rows = conn.execute(
        "SELECT r.*, s.name FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id"
        " WHERE r.status='已核准' AND r.handover_done=0 AND r.care_at IS NOT NULL AND r.final_warned=0"
        " AND r.start_date >= ?", (now.date().isoformat(),)).fetchall()
    conn.close()
    n = 0
    for r in rows:
        deadline = handover_deadline(r["start_date"])
        if not (final_warn_time(r["start_date"]) <= now < deadline):
            continue
        with db.transaction() as conn:
            if not conn.execute("UPDATE leave_requests SET final_warned=1 WHERE id=? AND final_warned=0 AND handover_done=0",
                                (r["id"],)).rowcount:
                continue
        span = _range_text(r["start_date"], r["end_date"])
        dl = deadline.strftime("%m-%d %H:%M")
        notify(r["soldier_id"], f"⚠ 最後提醒：你 {span} 的休假還沒回報交接完成，{dl} 會被系統自動取消。"
                                f"已經交接好的話，現在回覆「交接完成」就可以了。")
        if r["deputy_id"]:
            notify(r["deputy_id"], f"⚠ 最後提醒：{r['name']} {span} 的休假還沒回報交接完成，{dl} 會被系統自動取消。"
                                   f"如果你們已經交接好，你也可以回覆「交接完成」。")
        n += 1
    return n


def run_handover_deadline(now: datetime | None = None) -> int:
    """行政人員已關心、到了截止時間仍沒交接的休假：自動取消並退回假期天數。"""
    now = now or datetime.now()
    run_final_warnings(now)
    conn = db.connect()
    rows = conn.execute(
        "SELECT r.*, s.name FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id"
        " WHERE r.status='已核准' AND r.handover_done=0 AND r.care_at IS NOT NULL AND r.start_date >= ?",
        ((now.date() - timedelta(days=1)).isoformat(),)).fetchall()
    conn.close()
    done = 0
    for r in rows:
        deadline = handover_deadline(r["start_date"])
        start = deadline + timedelta(hours=HANDOVER_CANCEL_HOURS)
        # 關心要在截止前；現在已過截止、還沒放假
        if not (r["care_at"] < deadline.strftime("%Y-%m-%d %H:%M") and deadline <= now < start):
            continue
        with db.transaction() as conn:
            cur = conn.execute(  # 再確認一次，避免和「交接完成」同時發生
                "UPDATE leave_requests SET status='已取消', admin_note=?, updated_at=datetime('now','localtime')"
                " WHERE id=? AND status='已核准' AND handover_done=0",
                ("未在截止時間前完成工作交接，系統自動取消", r["id"]))
            if not cur.rowcount:
                continue
            conn.execute("UPDATE leave_balances SET days_left = days_left + ? WHERE soldier_id=? AND leave_type=?",
                         (r["days"], r["soldier_id"], r["leave_type"]))
            _event(conn, r["id"], "系統自動取消：未完成交接")
            _alert(conn, "handover_cancel",
                   f"申請 #{r['id']}（{r['name']} {_range_text(r['start_date'], r['end_date'])}）未在截止前完成交接，已自動取消", r["id"])
        span = _range_text(r["start_date"], r["end_date"])
        dl = deadline.strftime("%Y-%m-%d %H:%M")
        notify(r["soldier_id"], f"你 {span} 的{r['leave_type']}因為在 {dl} 前沒有完成工作交接，已被系統取消，"
                                f"{r['days']} 天假期已退回。\n如果其實已經交接好了，回覆「交接完成」就會幫你向行政人員申請恢復休假。")
        if r["deputy_id"]:
            notify(r["deputy_id"], f"{r['name']} {span} 的休假因未完成交接已取消，你不用代理了。")
        done += 1
    return done


# ---------- 自動取消後申請恢復（行政人員在 LINE 按一下就能決定） ----------

def _auto_cancelled(conn, soldier_id: int, request_id: int | None = None):
    """這個人（本人或代理人）被系統因未交接自動取消、還沒結束的休假。"""
    sql = ("SELECT r.* FROM leave_requests r WHERE (r.soldier_id=?1 OR r.deputy_id=?1) AND r.status='已取消'"
           " AND r.end_date >= ?2 AND EXISTS (SELECT 1 FROM request_events e WHERE e.request_id=r.id"
           " AND e.action='系統自動取消：未完成交接')")
    args = [soldier_id, date.today().isoformat()]
    if request_id:
        sql += " AND r.id=?3"
        args.append(request_id)
    return conn.execute(sql + " ORDER BY r.start_date LIMIT 1", args).fetchone()


def _auto_cancelled_all(conn, soldier_id: int) -> list:
    """這個人（本人或代理人）所有被系統因未交接自動取消、還沒結束的休假（附上本人姓名）。"""
    return conn.execute(
        "SELECT r.*, s.name FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id"
        " WHERE (r.soldier_id=?1 OR r.deputy_id=?1) AND r.status='已取消' AND r.end_date >= ?2"
        " AND EXISTS (SELECT 1 FROM request_events e WHERE e.request_id=r.id AND e.action='系統自動取消：未完成交接')"
        " ORDER BY r.start_date", (soldier_id, date.today().isoformat())).fetchall()


def _restore_staffing_warning(r) -> str:
    """恢復後會不會讓留守人數不夠：只提供資訊，由行政人員決定。"""
    conn = db.connect()
    unit_id = _unit_of(conn, r["soldier_id"])
    short = []
    d = max(_parse(r["start_date"]), date.today())
    while d <= _parse(r["end_date"]):
        s = staffing_on(conn, unit_id, d)
        if s["on_duty"] - 1 < s["min_on_duty"]:
            short.append(f"{d.strftime('%m-%d')}（恢復後留守 {s['on_duty'] - 1}/{s['min_on_duty']}）")
        d += timedelta(days=1)
    conn.close()
    return ("\n⚠ 注意：恢復後人力會不足：" + "、".join(short)) if short else ""


def pending_restores() -> list:
    conn = db.connect()
    rows = conn.execute(
        "SELECT r.id, r.soldier_id, r.start_date, r.end_date, r.leave_type, r.restore_requested_at, s.name, s.rank FROM leave_requests r"
        " JOIN soldiers s ON s.id=r.soldier_id WHERE r.restore_status='待決定' AND r.status='已取消' ORDER BY r.start_date"
    ).fetchall()
    conn.close()
    return [dict(r, warning=_restore_staffing_warning(r).replace("\n⚠ 注意：", "")) for r in rows]


def decide_restore(request_id: int, restore: bool) -> str:
    """行政人員決定：恢復休假（重新扣假期天數）或維持取消。只有第一個決定的人算數。"""
    with db.transaction() as conn:
        _forbid_self(conn, request_ids=[request_id], what="休假")
        r = conn.execute("SELECT r.*, s.name FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id WHERE r.id=?",
                         (request_id,)).fetchone()
        if not r or not r["restore_status"]:
            raise ServiceError(f"申請 #{request_id} 沒有在申請恢復休假。")
        if r["restore_status"] != "待決定":
            return f"申請 #{request_id} 已經由 {r['restore_by'] or '行政人員'} 決定「{r['restore_status']}」了。"
        if restore:
            if r["end_date"] < date.today().isoformat():
                raise ServiceError("這筆休假的日期已經過了，不能恢復。")
            bal = conn.execute("SELECT days_left FROM leave_balances WHERE soldier_id=? AND leave_type=?",
                               (r["soldier_id"], r["leave_type"])).fetchone()
            if not bal or bal["days_left"] < r["days"]:
                raise ServiceError(f"{r['name']} 的{r['leave_type']}餘額不夠 {r['days']} 天，不能恢復。")
            conn.execute("UPDATE leave_balances SET days_left = days_left - ? WHERE soldier_id=? AND leave_type=?",
                         (r["days"], r["soldier_id"], r["leave_type"]))
            conn.execute("UPDATE leave_requests SET status='已核准', admin_note=NULL, restore_status='已恢復', restore_by=?,"
                         " updated_at=datetime('now','localtime') WHERE id=?", (actor(), request_id))
            _event(conn, request_id, "恢復休假")
        else:
            conn.execute("UPDATE leave_requests SET restore_status='維持取消', restore_by=? WHERE id=?", (actor(), request_id))
            _event(conn, request_id, "維持取消")
        conn.execute("UPDATE admin_alerts SET done=1 WHERE kind='restore' AND ref_id=?", (request_id,))
    span = _range_text(r["start_date"], r["end_date"])
    if restore:
        notify(r["soldier_id"], f"行政人員已恢復你 {span} 的{r['leave_type']}，祝休假愉快！")
        if r["deputy_id"]:
            notify(r["deputy_id"], f"{r['name']} {span} 的休假已恢復，還是由你代理他的工作。")
        return f"已恢復 #{request_id} {r['name']} {span} 的休假（{actor() or '行政人員'}）。"
    notify(r["soldier_id"], f"行政人員決定你 {span} 的休假維持取消，如有疑問請直接聯絡行政人員。")
    return f"已決定 #{request_id} {r['name']} {span} 維持取消（{actor() or '行政人員'}）。"


# ---------- 行政人員的 LINE：有需要人決定的事才推播 ----------

ADMIN_BIND_MINUTES = 10


def notify_admins(message: str, quick: list[tuple[str, str]] | None = None, exclude_soldier: int | None = None) -> int:
    """推播給所有已綁定 LINE 的行政人員（沒人綁定時只留紀錄，後台還是看得到）。
    exclude_soldier：這件事的當事人如果自己也是行政人員，不推給他（自己的事不能自己處理）。"""
    conn = db.connect()
    targets = [r["line_user_id"] for r in conn.execute(
        "SELECT line_user_id FROM admins WHERE active=1 AND line_user_id IS NOT NULL"
        " AND (soldier_id IS NULL OR soldier_id<>?)", (exclude_soldier or 0,))]
    conn.execute("INSERT INTO admin_notifications (message, sent_to) VALUES (?, ?)", (message, len(targets)))
    conn.close()
    for t in targets:
        if not t.startswith("dev-"):
            line_api.push(t, message, quick, admin=True)
    return len(targets)


def admin_by_line(line_user_id: str):
    conn = db.connect()
    a = conn.execute("SELECT * FROM admins WHERE line_user_id=? AND active=1", (line_user_id,)).fetchone()
    conn.close()
    return a


def admin_bind_code(admin_id: int) -> str:
    code = f"{secrets.randbelow(1_000_000):06d}"
    expires = (datetime.now() + timedelta(minutes=ADMIN_BIND_MINUTES)).isoformat()
    with db.transaction() as conn:
        conn.execute("UPDATE admins SET bind_code=?, bind_code_expires=? WHERE id=?", (code, expires, admin_id))
    return code


def admin_bind_line(line_user_id: str, code: str) -> str:
    now = datetime.now().isoformat()
    with db.transaction() as conn:
        if _too_many_fails(conn, line_user_id):
            raise ServiceError("嘗試太多次了，請 1 小時後再試。")
        a = conn.execute("SELECT * FROM admins WHERE bind_code=? AND active=1", (code.strip(),)).fetchone()
        if not a or a["bind_code_expires"] < now:
            conn.execute("INSERT INTO bind_failures (line_user_id) VALUES (?)", (line_user_id,))
            fail = "行政綁定碼不正確或已過期，請到後台「行政人員與備份」重新產生。"
        else:
            fail = None
            conn.execute("UPDATE admins SET line_user_id=NULL WHERE line_user_id=?", (line_user_id,))
            conn.execute("UPDATE admins SET line_user_id=?, bind_code=NULL, bind_code_expires=NULL WHERE id=?",
                         (line_user_id, a["id"]))
    if fail:
        raise ServiceError(fail)
    return (f"行政人員「{a['name']}」已綁定這個 LINE。之後需要你決定的事（申請恢復休假、未回報返營）"
            f"和每天 {DIGEST_TIME} 的待辦摘要會傳到這裡，可以直接按按鈕處理。輸入「待辦」可以隨時查看。")


def admin_unbind_line(admin_id: int) -> None:
    with db.transaction() as conn:
        conn.execute("UPDATE admins SET line_user_id=NULL WHERE id=?", (admin_id,))


def admin_todo_text() -> str | None:
    """待辦摘要（一則訊息）；沒有待辦回傳 None。"""
    d = dashboard()
    conn = db.connect()
    need_quota = conn.execute("SELECT COUNT(*) FROM soldiers WHERE quota_set=0").fetchone()[0]
    q_admin, q_sup = (conn.execute("SELECT COUNT(*) FROM quota_disputes WHERE status=?", (s,)).fetchone()[0]
                      for s in DISPUTE_OPEN)
    conn.close()
    items = [("待審核申請", d["pending"]), ("申請恢復休假", len(pending_restores())), ("新加入、待設定假期天數", need_quota),
             ("假期天數疑問", q_admin), ("假期天數疑問（已轉主管）", q_sup),
             ("未回報返營", len(d["no_return"])), ("明天休假、還沒交接", len(d["no_handover"])),
             ("7 天內休假、沒有代理人", len(d["no_deputy"])), ("換休待主管核准", d["swaps"]),
             ("問題待回覆", d["inquiries"]), ("AI 提醒待確認", d["proactive"])]
    items = [(k, n) for k, n in items if n]
    if not items:
        return None
    return "📋 排休小助理待辦\n" + "\n".join(f"・{k}：{n}" for k, n in items) + f"\n後台：{BASE_URL}/admin"


def run_daily_digest(now: datetime | None = None) -> bool:
    """每天 DIGEST_TIME 推播一則待辦摘要給行政人員（一天只一次，沒有待辦就不發）。"""
    now = now or datetime.now()
    h, m = (int(x) for x in DIGEST_TIME.split(":"))
    if (now.hour, now.minute) < (h, m):
        return False
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM jobs_done WHERE name='digest' AND day=?", (now.date().isoformat(),)).fetchone():
            return False
        conn.execute("INSERT INTO jobs_done (name, day) VALUES ('digest', ?)", (now.date().isoformat(),))
    text = admin_todo_text()
    if text:
        notify_admins(text)
    return bool(text)


DEPUTY_RULE = "代理人要同單位，而且同為軍官、同為士官或同為兵（軍官沒有其他軍官可代理時，由士官代理）"


def _deputy_classes(conn, r) -> tuple[str, ...]:
    """這筆申請可以由哪些階級類別代理：同類別；軍官如果同單位沒有其他軍官能代理（沒有人或都在休假），也可以由士官代理。"""
    me = conn.execute("SELECT * FROM soldiers WHERE id=?", (r["soldier_id"],)).fetchone()
    cls = rank_class(me["rank"])
    if cls != "軍官":
        return (cls,)
    s_, e_ = _parse(r["start_date"]), _parse(r["end_date"])
    free_officer = any(rank_class(s["rank"]) == "軍官" and not _own_overlap(conn, s["id"], s_, e_)
                       for s in conn.execute("SELECT * FROM soldiers WHERE unit_id=? AND id!=?", (me["unit_id"], me["id"])))
    return ("軍官",) if free_officer else ("軍官", "士官")


def deputy_candidates(request_id: int) -> list:
    """可以當代理人的人：同單位、同階級類別（軍官／士官／兵）；軍官沒有其他軍官能代理時改列士官。同職務的排前面。"""
    conn = db.connect()
    r = conn.execute("SELECT * FROM leave_requests WHERE id=?", (request_id,)).fetchone()
    me = conn.execute("SELECT * FROM soldiers WHERE id=?", (r["soldier_id"],)).fetchone()
    allowed = _deputy_classes(conn, r)
    out = []
    for s in conn.execute("SELECT * FROM soldiers WHERE unit_id=? AND id!=? ORDER BY (role=?) DESC, id",
                          (me["unit_id"], r["soldier_id"], me["role"])):
        if rank_class(s["rank"]) not in allowed:
            continue
        busy = _own_overlap(conn, s["id"], _parse(r["start_date"]), _parse(r["end_date"]))
        out.append({"id": s["id"], "label": f"{s['rank']} {s['name']}（{s['role']}{'・同職務' if s['role'] == me['role'] else ''}）",
                    "busy": bool(busy)})
    conn.close()
    return out


def deputy_check(request_id: int) -> dict:
    """後台顯示用：申請人的階級類別，以及目前的代理人符不符合規定。"""
    conn = db.connect()
    r = conn.execute("SELECT r.deputy_id, s.rank, d.rank AS d_rank, d.name AS d_name FROM leave_requests r"
                     " JOIN soldiers s ON s.id=r.soldier_id LEFT JOIN soldiers d ON d.id=r.deputy_id WHERE r.id=?",
                     (request_id,)).fetchone()
    full = conn.execute("SELECT * FROM leave_requests WHERE id=?", (request_id,)).fetchone()
    allowed = _deputy_classes(conn, full)
    conn.close()
    cls = rank_class(r["rank"])
    bad = bool(r["deputy_id"]) and rank_class(r["d_rank"]) not in allowed
    return {"cls": cls, "bad": bad, "bad_text": f"{r['d_name']} 是{rank_class(r['d_rank'])}" if bad else "",
            "fallback": len(allowed) > 1, "allowed": "或".join(allowed)}


# ---------- 換休協調 ----------

def _future_active(conn, soldier_id: int):
    return conn.execute(
        f"SELECT * FROM leave_requests WHERE soldier_id=? AND status IN ({','.join('?' * len(ACTIVE))})"
        f" AND start_date > ? ORDER BY start_date",
        (soldier_id, *ACTIVE, date.today().isoformat()),
    ).fetchall()


def unit_member(soldier_id: int, name: str) -> bool:
    """同單位有沒有這個名字的人（判斷使用者說的是人名還是職務）。"""
    conn = db.connect()
    row = conn.execute("SELECT 1 FROM soldiers WHERE unit_id=(SELECT unit_id FROM soldiers WHERE id=?) AND id!=?"
                       " AND name LIKE ?", (soldier_id, soldier_id, f"%{name}%")).fetchone()
    conn.close()
    return bool(row)


def rank_class(rank: str) -> str:
    """階級類別：換休只能軍官和軍官、士官和士官、兵和兵。"""
    r = (rank or "").strip()
    if re.search(r"[尉校將]", r):
        return "軍官"
    if "士" in r:   # 下士、中士、上士、士官長
        return "士官"
    if "兵" in r:   # 二兵、一兵、上兵
        return "兵"
    return r or "（未填階級）"


def _swap_mismatch(me, other) -> str | None:
    """不能互換的原因；可以換就回傳 None。"""
    if other["unit_id"] != me["unit_id"]:
        return f"{other['name']} 和你不同單位"
    if other["role"] != me["role"]:
        return f"{other['name']} 的職務是「{other['role']}」，你是「{me['role']}」"
    if rank_class(other["rank"]) != rank_class(me["rank"]):
        return f"{other['name']} 是{rank_class(other['rank'])}，你是{rank_class(me['rank'])}"
    return None


SWAP_RULE = "換休只限同單位、同職務，而且同為軍官、同為士官或同為兵的人員"


def _swap_blocked(conn, a_id: int, b_id: int) -> bool:
    return bool(conn.execute("SELECT 1 FROM swaps WHERE status IN ('待對方同意','待主管核准') AND"
                             " (requester_request_id IN (?,?) OR target_request_id IN (?,?))",
                             (a_id, b_id, a_id, b_id)).fetchone())


def _my_swap_leave(conn, soldier_id: int, my_request_id: int | None):
    mine = _future_active(conn, soldier_id)
    if my_request_id:
        mine = [r for r in mine if r["id"] == my_request_id]
        if not mine:
            raise ServiceError(f"申請 #{my_request_id} 不是你還沒開始的休假，沒辦法拿來換。")
    if not mine:
        raise ServiceError("你目前沒有可以換的休假（要是還沒開始、待審核或已核准的申請）。")
    if len(mine) > 1:
        lst = "、".join(f"#{r['id']}（{_range_text(r['start_date'], r['end_date'])}）" for r in mine)
        raise ServiceError(f"你有好幾筆休假：{lst}，請告訴我要拿哪一筆換，例如「用 #{mine[0]['id']} 換休」。")
    return mine[0]


def _swappable(conn, me, my_req, other) -> list:
    """對方可以和我這筆互換的休假（天數相同、換了不會和雙方其他休假重疊、沒有處理中的換休單）。"""
    out = []
    for r in _future_active(conn, other["id"]):
        if r["days"] != my_req["days"] or _swap_blocked(conn, my_req["id"], r["id"]):
            continue
        if _own_overlap(conn, me["id"], _parse(r["start_date"]), _parse(r["end_date"]), my_req["id"]) or \
           _own_overlap(conn, other["id"], _parse(my_req["start_date"]), _parse(my_req["end_date"]), r["id"]):
            continue
        out.append(r)
    return out


RULE_NOTES_TIMING = {  # 不用提前申請的假別，什麼時候要申請（和 data/rules.md 一致）
    "病假": "不用提前申請，急病可以事後 3 天內補",
    "喪假": "不用提前申請，可以事後補",
    "陪產假": "不用提前申請，要在配偶生產前後 15 天內休完",
}


def _type_rule(lt: str) -> list[str]:
    """一種假別的規定重點（天數、提前幾天、要填什麼、要附什麼），依系統實際設定產生。"""
    parts = []
    if lt in ("榮譽假", "慰勞假"):
        parts.append("天數由單位核給")
    elif lt in SPECIAL_TYPES:
        parts.append(f"最多 {db.SPECIAL_QUOTA[lt]} 天" + ("（依與往生者的關係）" if lt == "喪假" else ""))
    elif lt in db.SPECIAL_QUOTA:
        parts.append(f"每年 {db.SPECIAL_QUOTA[lt]} 天")
    if lt in MAX_CONSECUTIVE:
        parts.append(f"一次最多連休 {MAX_CONSECUTIVE[lt]} 天")
    parts.append(f"休假日 {NOTICE_DAYS[lt]} 天前申請" if lt in NOTICE_DAYS else RULE_NOTES_TIMING.get(lt, "不用提前申請"))
    if lt in REASON_REQUIRED:
        parts.append(f"要填{REASON_REQUIRED[lt]}")
    if lt in DOCS_REQUIRED:
        parts.append(f"要附{DOCS_REQUIRED[lt]}")
    if lt == "婚假":
        parts.append("要在結婚登記日前後三個月內休完")
    return parts


def leave_types_by(topic: str) -> str:
    """「哪些假要上傳檔案／要提前申請／要填事由」：只回答問的那一項，依系統實際設定產生。"""
    if topic == "docs":
        lines = ["📎 這 4 種假要上傳證明文件，沒有上傳無法送出："]
        lines += [f"・{lt}：{doc}" for lt, doc in DOCS_REQUIRED.items()]
        lines += ["", "不用上傳的：" + "、".join(t for t in LEAVE_TYPES if t not in DOCS_REQUIRED) + "。",
                  "申請時表單上會標「必填」，可以上傳 PDF、JPG、PNG（5MB 以內）。"]
    elif topic == "notice":
        lines = ["⏰ 要提前申請的假："]
        lines += [f"・{lt}：休假日 {n} 天前" for lt, n in NOTICE_DAYS.items()]
        lines += ["", "不用提前申請的："]
        lines += [f"・{lt}：{RULE_NOTES_TIMING.get(lt, '不用提前申請').replace('不用提前申請，', '')}"
                  for lt in LEAVE_TYPES if lt not in NOTICE_DAYS]
        lines += ["", "來不及提前的臨時狀況，請直接聯絡行政人員。"]
    else:  # reason
        lines = ["✏️ 要填寫事由的假："]
        lines += [f"・{lt}：要填{what}" for lt, what in REASON_REQUIRED.items()]
        lines += ["", "其他假別的事由是選填。填的內容只有行政人員看得到。"]
    lines.append(f"完整規定：{BASE_URL}/rules")
    return "\n".join(lines)


def leave_types_text(soldier_id: int) -> str:
    """「有什麼假可以請？」：全部假別、本人還可以請幾天、每種假的重點。"""
    left = {b["假別"]: b["可申請天數"] for b in balances(soldier_id)}
    lines = ["📅 可以請的假有這 7 種（括號是你還可以請的天數）："]
    for lt in LEAVE_TYPES:
        lines.append(f"・{lt}（剩 {left.get(lt, 0)} 天）：" + "，".join(_type_rule(lt)))
    lines += ["", "榮譽假、慰勞假是一般休假；事假、病假是臨時有事或生病；婚假、喪假、陪產假要有對應的事由和證明。",
              "想申請的話直接說，例如「我要請榮譽假 12/25 到 12/26」。",
              f"完整規定：{BASE_URL}/rules"]
    return "\n".join(lines)


def rules_overview() -> str:
    """「所有請假規則」的總覽：由程式依系統實際的設定產生（不經過 AI，不會講錯）。完整規定在網頁上。"""
    lines = ["📋 請假規則總覽"] + [f"・{lt}：" + "，".join(_type_rule(lt)) for lt in LEAVE_TYPES]
    lines += [
        "",
        "🕗 時間：休假第一天 " + LEAVE_START_TIME + " 放假，最後一天 " + RETURN_TIME + " 前返營，回營後回覆「已返營」。",
        "🤝 交接：核准後行政人員會指定代理人，休假前要完成交接並回覆「交接完成」；沒交接可能被自動取消。",
        "🔁 換休：說「我要換休」，系統幫你找同單位、同職務、同階級類別（軍官／士官／兵）的人互換，主管核准後生效。",
        "👥 人力：每天要留最低留守人數，人力不夠時可能請你改期。",
        "❌ 取消：草稿、待審核、退回補件可以自己取消；已核准的要找行政人員。",
        "",
        f"完整規定：{BASE_URL}/rules",
        "想問某一種假的細節，直接問我，例如「婚假要附什麼文件？」",
    ]
    return "\n".join(lines)


def my_future_leaves(soldier_id: int) -> list[dict]:
    """還沒開始、可以拿來換休的休假。"""
    conn = db.connect()
    rows = [{"id": r["id"], "leave_type": r["leave_type"], "days": r["days"],
             "dates": _range_text(r["start_date"], r["end_date"]), "status": r["status"]}
            for r in _future_active(conn, soldier_id)]
    conn.close()
    return rows


def swap_candidates(soldier_id: int, my_request_id: int | None = None) -> dict:
    """系統自動找可以換休的對象：同單位、同職務、同階級類別，天數一樣。
    只列出日期，不列出是誰（選了之後才會通知對方），避免把別人的休假告訴其他人。"""
    conn = db.connect()
    try:
        me = conn.execute("SELECT * FROM soldiers WHERE id=?", (soldier_id,)).fetchone()
        my_req = _my_swap_leave(conn, soldier_id, my_request_id)
        peers = conn.execute("SELECT * FROM soldiers WHERE unit_id=? AND id!=? AND role=? ORDER BY adjust_count, id",
                             (me["unit_id"], soldier_id, me["role"])).fetchall()
        peers = [p for p in peers if rank_class(p["rank"]) == rank_class(me["rank"])]
        options, seen = [], set()
        for p in peers:
            for r in _swappable(conn, me, my_req, p):
                key = (r["start_date"], r["end_date"])
                if key in seen:
                    continue  # 同一段日期只列一次
                seen.add(key)
                options.append({"request_id": r["id"], "dates": _range_text(r["start_date"], r["end_date"]),
                                "start": r["start_date"], "status": r["status"]})
        options.sort(key=lambda o: o["start"])
    finally:
        conn.close()
    return {"my_request_id": my_req["id"], "my_dates": _range_text(my_req["start_date"], my_req["end_date"]),
            "days": my_req["days"], "leave_type": my_req["leave_type"], "role": me["role"],
            "rank_class": rank_class(me["rank"]), "peers": len(peers), "options": options[:8]}


def request_swap(soldier_id: int, target_name: str = "", my_request_id: int | None = None,
                 their_request_id: int | None = None) -> dict:
    """送出換休單。對象可以是：系統配對清單裡選的那一筆（their_request_id），或使用者指定的姓名。"""
    target_name = (target_name or "").strip()
    if not (target_name or their_request_id):
        raise ServiceError("請說「我要換休」，我會幫你找同職務的人。")
    with db.transaction() as conn:
        me = conn.execute("SELECT * FROM soldiers WHERE id=?", (soldier_id,)).fetchone()
        if their_request_id:
            their_req = conn.execute(f"SELECT * FROM leave_requests WHERE id=? AND status IN ({','.join('?' * len(ACTIVE))})"
                                     " AND start_date > ?", (their_request_id, *ACTIVE, date.today().isoformat())).fetchone()
            if not their_req:
                raise ServiceError("這個時段已經不能換了（可能剛被取消或改期），請再說一次「我要換休」。")
            target = conn.execute("SELECT * FROM soldiers WHERE id=?", (their_req["soldier_id"],)).fetchone()
        else:
            target = conn.execute("SELECT * FROM soldiers WHERE unit_id=? AND id!=? AND name LIKE ?",
                                  (me["unit_id"], soldier_id, f"%{target_name}%")).fetchone()
            if not target:
                raise ServiceError(f"同單位找不到「{target_name}」。說「我要換休」，我會幫你找同職務的人。")
        why = _swap_mismatch(me, target)
        if why or target["id"] == soldier_id:
            raise ServiceError(f"{why or '不能和自己換休'}，沒辦法換休。{SWAP_RULE}。")
        my_req = _my_swap_leave(conn, soldier_id, my_request_id)
        ok = _swappable(conn, me, my_req, target)
        if their_request_id:
            their_req = next((r for r in ok if r["id"] == their_request_id), None)
            if not their_req:
                raise ServiceError("這個時段和你的休假天數不同、換了會重疊，或已經有換休單在處理，沒辦法互換。")
        else:
            if not ok:
                raise ServiceError(f"{target['name']} 目前沒有可以和你互換的 {my_req['days']} 天休假"
                                   "（天數要一樣、換了不能和其他休假重疊）。")
            their_req = ok[0]
        cur = conn.execute(
            "INSERT INTO swaps (requester_id, requester_request_id, target_id, target_request_id, status)"
            " VALUES (?,?,?,?, '待對方同意')",
            (soldier_id, my_req["id"], target["id"], their_req["id"]),
        )
        swap_id = cur.lastrowid
    mine_t = _range_text(my_req["start_date"], my_req["end_date"])
    theirs_t = _range_text(their_req["start_date"], their_req["end_date"])
    notify(target["id"],
           f"{me['rank']} {me['name']} 想和你換休（換休單 {swap_id}）：\n他的 {mine_t} ↔ 你的 {theirs_t}\n"
           f"同意請回覆「同意換休 {swap_id}」，不同意請回覆「拒絕換休 {swap_id}」。雙方同意後還要主管核准。")
    return {"換休單": swap_id, "對象": target["name"], "你的休假": mine_t, "對方的休假": theirs_t,
            "狀態": "待對方同意", "下一步": f"已通知 {target['name']}，對方同意後會交給主管核准"}


def respond_swap(soldier_id: int, swap_id: int, accept: bool) -> str:
    with db.transaction() as conn:
        sw = conn.execute("SELECT * FROM swaps WHERE id=? AND target_id=?", (swap_id, soldier_id)).fetchone()
        if not sw:
            raise ServiceError(f"找不到要給你回覆的換休單 {swap_id}。")
        if sw["status"] != "待對方同意":
            raise ServiceError(f"換休單 {swap_id} 目前是「{sw['status']}」，不需要再回覆。")
        new = "待主管核准" if accept else "對方拒絕"
        conn.execute("UPDATE swaps SET status=?, updated_at=datetime('now','localtime') WHERE id=?", (new, swap_id))
        me = conn.execute("SELECT name FROM soldiers WHERE id=?", (soldier_id,)).fetchone()["name"]
        other = conn.execute("SELECT name FROM soldiers WHERE id=?", (sw["requester_id"],)).fetchone()["name"]
        if accept:
            _alert(conn, "swap", f"換休單 {swap_id} 雙方已同意，等待主管核准", swap_id)
    if accept:
        notify_supervisors(f"🔁 換休單 {swap_id}：{other} 和 {me} 雙方已同意互換休假，請主管核准。\n{BASE_URL}/admin/swaps")
    notify(sw["requester_id"], f"{me} {'同意' if accept else '拒絕'}了換休單 {swap_id}。"
           + ("接下來等主管核准。" if accept else ""))
    return f"已{'同意' if accept else '拒絕'}換休單 {swap_id}。" + ("接下來等主管核准。" if accept else "")


def admin_swaps() -> list:
    conn = db.connect()
    rows = conn.execute(
        "SELECT w.*, a.name AS a_name, b.name AS b_name,"
        " ra.start_date AS a_start, ra.end_date AS a_end, rb.start_date AS b_start, rb.end_date AS b_end"
        " FROM swaps w JOIN soldiers a ON a.id=w.requester_id JOIN soldiers b ON b.id=w.target_id"
        " JOIN leave_requests ra ON ra.id=w.requester_request_id JOIN leave_requests rb ON rb.id=w.target_request_id"
        " ORDER BY w.id DESC"
    ).fetchall()
    conn.close()
    return rows


def admin_decide_swap(swap_id: int, approve: bool, note: str = "") -> str:
    with db.transaction() as conn:
        _need_supervisor("換休要由主管核准。")
        sw = conn.execute("SELECT * FROM swaps WHERE id=?", (swap_id,)).fetchone()
        if not sw or sw["status"] != "待主管核准":
            raise ServiceError("這張換休單目前不能核准。")
        _forbid_self(conn, soldier_ids=[sw["requester_id"], sw["target_id"]], what="換休單")
        if approve:
            a = conn.execute("SELECT * FROM leave_requests WHERE id=?", (sw["requester_request_id"],)).fetchone()
            b = conn.execute("SELECT * FROM leave_requests WHERE id=?", (sw["target_request_id"],)).fetchone()
            for r, other in ((a, b), (b, a)):
                conn.execute(
                    "UPDATE leave_requests SET start_date=?, end_date=?, reminded_handover=0, reminded_deputy=0, alerted_handover=0, care_at=NULL, care_note=NULL, care_by=NULL, final_warned=0, reminded_start=0,"
                    " reminded_return=0, reminded_return_eve=0, deputy_id=NULL, updated_at=datetime('now','localtime') WHERE id=?",
                    (other["start_date"], other["end_date"], r["id"]),
                )
                _event(conn, r["id"], "換休")
        new = "已完成" if approve else "已駁回"
        conn.execute("UPDATE swaps SET status=?, admin_note=?, decided_by=?, updated_at=datetime('now','localtime') WHERE id=?",
                     (new, note.strip() or None, actor(), swap_id))
        conn.execute("UPDATE admin_alerts SET done=1 WHERE kind='swap' AND ref_id=?", (swap_id,))
    msg = f"換休單 {swap_id} {'已由主管核准，休假日期已互換' if approve else '主管未核准，原本的休假不變'}。"
    if note.strip():
        msg += f"\n主管說明：{note.strip()}"
    notify(sw["requester_id"], msg)
    notify(sw["target_id"], msg)
    return new


# ---------- 詢問行政人員（AI 不確定時轉交） ----------

def create_inquiry(soldier_id: int, question: str) -> dict:
    question = (question or "").strip()
    if not question:
        raise ServiceError("請告訴我要問行政人員什麼問題。")
    with db.transaction() as conn:
        cur = conn.execute("INSERT INTO inquiries (soldier_id, question) VALUES (?,?)", (soldier_id, question[:500]))
        _alert(conn, "inquiry", f"有新的問題待回覆（#{cur.lastrowid}）", cur.lastrowid)
    return {"問題編號": cur.lastrowid, "狀態": "已轉交行政人員，回覆後會用 LINE 通知你"}


def admin_inquiries() -> list:
    conn = db.connect()
    rows = conn.execute(
        "SELECT q.*, s.name, s.rank, u.name AS unit_name FROM inquiries q JOIN soldiers s ON s.id=q.soldier_id"
        " JOIN units u ON u.id=s.unit_id ORDER BY q.status='已回覆', q.id DESC"
    ).fetchall()
    conn.close()
    return rows


def answer_inquiry(inquiry_id: int, answer: str) -> None:
    answer = answer.strip()
    if not answer:
        raise ServiceError("請輸入回覆內容。")
    with db.transaction() as conn:
        q = conn.execute("SELECT * FROM inquiries WHERE id=?", (inquiry_id,)).fetchone()
        if not q:
            raise ServiceError("找不到問題。")
        _forbid_self(conn, soldier_ids=[q["soldier_id"]], what="問題")
        conn.execute("UPDATE inquiries SET answer=?, status='已回覆', answered_at=datetime('now','localtime'),"
                     " answered_by=? WHERE id=?", (answer, actor(), inquiry_id))
        conn.execute("UPDATE admin_alerts SET done=1 WHERE kind='inquiry' AND ref_id=?", (inquiry_id,))
    notify(q["soldier_id"], f"行政人員回覆你的問題（#{inquiry_id}）：\n問：{q['question']}\n答：{answer}")


# ---------- 公告（颱風與突發狀況） ----------

def create_announcement(title: str, content: str, source: str = "", unit_id: int | None = None) -> int:
    title, content = title.strip(), content.strip()
    if not title or not content:
        raise ServiceError("公告標題和內容都要填寫。")
    conn = db.connect()
    sql = "SELECT id FROM soldiers WHERE line_user_id IS NOT NULL"
    targets = [r["id"] for r in conn.execute(sql + (" AND unit_id=?" if unit_id else ""), (unit_id,) if unit_id else ())]
    cur = conn.execute("INSERT INTO announcements (title, content, source, unit_id, sent_count, created_by) VALUES (?,?,?,?,?,?)",
                       (title, content, source.strip() or None, unit_id, len(targets), actor()))
    conn.close()
    text = (f"📢 {title}\n{content}"
            + (f"\n資料來源：{source.strip()}" if source.strip() else "")
            + "\n\n是否調整休假或返營，依權責人員決定，請留意幹部通知。")
    for sid in targets:
        notify(sid, text)
    return cur.lastrowid


def announcements(limit: int = 20, unit_id: int | None = None) -> list:
    conn = db.connect()
    if unit_id:
        rows = conn.execute("SELECT * FROM announcements WHERE unit_id IS NULL OR unit_id=? ORDER BY id DESC LIMIT ?",
                            (unit_id, limit)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM announcements ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return rows


def latest_announcements(soldier_id: int) -> list[dict]:
    conn = db.connect()
    unit_id = _unit_of(conn, soldier_id)
    conn.close()
    return [{"標題": a["title"], "內容": a["content"], "時間": a["created_at"], "來源": a["source"] or "單位公告"}
            for a in announcements(3, unit_id)]


# ---------- 休假、交接、返營提醒（排程每 10 分鐘執行一次） ----------

def run_reminders(today: date | None = None) -> int:
    today = today or date.today()
    tomorrow = today + timedelta(days=1)
    sent = 0
    conn = db.connect()
    rows = conn.execute(
        "SELECT r.*, s.name, d.name AS deputy_name FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id"
        " LEFT JOIN soldiers d ON d.id=r.deputy_id WHERE r.status='已核准' AND r.end_date >= ?", (today.isoformat(),)
    ).fetchall()
    for r in rows:
        start, end = date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])
        span = _range_text(r["start_date"], r["end_date"])
        # 1. 休假前 3 天內：提醒交接
        if 0 < (start - today).days <= 3 and not r["handover_done"] and not r["reminded_handover"]:
            notify(r["soldier_id"], f"提醒：你 {span} 的休假快到了，請在休假前完成工作交接，完成後回覆「交接完成」。")
            conn.execute("UPDATE leave_requests SET reminded_handover=1 WHERE id=?", (r["id"],))
            sent += 1
        # 1b. 同樣時間提醒代理人
        if 0 < (start - today).days <= 3 and r["deputy_id"] and not r["handover_done"] and not r["reminded_deputy"]:
            notify(r["deputy_id"], f"提醒：{r['name']} {span} 休假由你代理，請在他休假前和他完成工作交接，完成後回覆「交接完成」。")
            conn.execute("UPDATE leave_requests SET reminded_deputy=1 WHERE id=?", (r["id"],))
            sent += 1
        # 1c. 明天就要休假卻還沒交接：通知行政人員（只提醒，不擋休假）
        if start == tomorrow and not r["handover_done"] and not r["alerted_handover"]:
            _alert(conn, "no_handover", f"申請 #{r['id']}（{r['name']} {span}）明天開始休假，尚未完成工作交接", r["id"])
            conn.execute("UPDATE leave_requests SET alerted_handover=1 WHERE id=?", (r["id"],))
        # 2. 明天開始休假
        if start == tomorrow and not r["reminded_start"]:
            extra = f"\n代理人：{r['deputy_name']}" if r["deputy_name"] else ""
            if not r["handover_done"]:
                extra += "\n還沒回報交接的話，完成後請回覆「交接完成」。"
            notify(r["soldier_id"], f"提醒：你明天（{r['start_date']}）{LEAVE_START_TIME} 開始休{r['leave_type']}，請在 {r['end_date']} {RETURN_TIME} 前返營。祝休假愉快！{extra}")
            conn.execute("UPDATE leave_requests SET reminded_start=1 WHERE id=?", (r["id"],))
            if not r["deputy_id"]:
                _alert(conn, "no_deputy", f"申請 #{r['id']}（{r['name']} {span}）明天開始休假，尚未指定代理人", r["id"])
            sent += 1
        # 2b. 明天收假（休 2 天以上才需要；休 1 天的在前一天提醒裡已經寫了返營時間）
        if end == tomorrow and start < end and not r["reminded_return_eve"]:
            notify(r["soldier_id"], f"提醒：你的休假明天（{r['end_date']}）結束，請在明天 {RETURN_TIME} 前返營，回到營區後請回覆「已返營」。")
            conn.execute("UPDATE leave_requests SET reminded_return_eve=1 WHERE id=?", (r["id"],))
            sent += 1
        # 3. 今天收假
        if end == today and not r["reminded_return"]:
            notify(r["soldier_id"], f"提醒：你的休假今天結束，請在今天（{r['end_date']}）{RETURN_TIME} 前返營，回到營區後請回覆「已返營」。")
            conn.execute("UPDATE leave_requests SET reminded_return=1 WHERE id=?", (r["id"],))
            sent += 1
    conn.close()
    return sent


# ---------- AI 主動提醒：程式找出「值得提醒的情況」，AI 決定怎麼提醒，行政人員確認後才發送 ----------

def proactive_situations(today: date | None = None, horizon: int = 14) -> list[dict]:
    """找出需要主動處理的情況（事實由程式算，不交給 AI 判斷）。

    1. shortage：未來 horizon 天內，因為還沒核准的申請造成人力不足 → 可以先請某人改期。
    2. unused：榮譽假、慰勞假還剩很多，未來 30 天又沒有排假的人 → 提醒他可以安排休假。
    """
    today = today or date.today()
    out: list[dict] = []
    conn = db.connect()
    seen_groups = set()
    for u in conn.execute("SELECT * FROM units ORDER BY id").fetchall():
        for i in range(3, horizon + 1):  # 3 天內的來不及改，交給行政人員處理
            d = today + timedelta(days=i)
            s = staffing_on(conn, u["id"], d)
            if s["on_duty"] >= s["min_on_duty"]:
                continue
            pending = [p for p in s["on_leave"] if p["status"] in ("待審核", "審核中")]
            if not pending:
                continue
            group = tuple(sorted(p["id"] for p in pending))
            if group in seen_groups:
                continue
            seen_groups.add(group)
            cands = []
            for p in pending:
                r = conn.execute("SELECT * FROM leave_requests WHERE id=?", (p["id"],)).fetchone()
                alts = find_alternatives(conn, u["id"], r["days"], date.fromisoformat(r["start_date"]), count=3,
                                         soldier_id=r["soldier_id"])
                cands.append({"request_id": r["id"], "soldier_id": r["soldier_id"], "name": p["name"],
                              "adjust_count": p["adjust_count"], "leave_type": r["leave_type"],
                              "dates": _range_text(r["start_date"], r["end_date"]), "days": r["days"],
                              "alternatives": alts})
            fewest = min(c["adjust_count"] for c in cands)
            out.append({"kind": "shortage", "unit": u["name"], "date": d.isoformat(),
                        "on_duty": s["on_duty"], "min_on_duty": s["min_on_duty"],
                        "candidates": cands,
                        "fair_ids": [c["request_id"] for c in cands if c["adjust_count"] == fewest and c["alternatives"]],
                        "key": f"shortage:{d.isoformat()}:{','.join(map(str, group))}"})

    week = today.isocalendar()
    for s in conn.execute("SELECT id, name FROM soldiers ORDER BY id").fetchall():
        busy = conn.execute(
            "SELECT 1 FROM leave_requests WHERE soldier_id=? AND status IN ('草稿','待審核','審核中','已核准','退回補件')"
            " AND end_date >= ? AND start_date <= ?",
            (s["id"], today.isoformat(), (today + timedelta(days=30)).isoformat())).fetchone()
        if busy:
            continue
        bal = {b["假別"]: b["可申請天數"] for b in balances(s["id"])}
        lt = max(("榮譽假", "慰勞假"), key=lambda t: bal.get(t, 0))
        if bal.get(lt, 0) < 3:
            continue
        sug = suggest_dates(s["id"], 2, (today + timedelta(days=7)).isoformat(),
                            (today + timedelta(days=30)).isoformat(), lt)
        if not sug["建議日期"]:
            continue
        out.append({"kind": "unused", "soldier_id": s["id"], "name": s["name"], "leave_type": lt,
                    "days_left": bal[lt], "suggestions": sug["建議日期"][:3],
                    "key": f"unused:{s['id']}:{week[0]}-{week[1]}"})
    conn.close()
    return out


def reschedule_request(soldier_id: int, request_id: int, start_date: str, end_date: str) -> str:
    """把一筆還沒核准的申請改到新的日期（使用者回覆 AI 主動提醒時使用）。"""
    start, end = _parse(start_date), _parse(end_date)
    with db.transaction() as conn:
        r = conn.execute("SELECT * FROM leave_requests WHERE id=? AND soldier_id=?", (request_id, soldier_id)).fetchone()
        if not r:
            raise ServiceError(f"找不到你的申請 #{request_id}。")
        if r["status"] not in ("待審核", "審核中", "退回補件"):
            raise ServiceError(f"申請 #{request_id} 目前是「{r['status']}」，不能改日期。")
        days = (end - start).days + 1
        if days != r["days"]:
            raise ServiceError("新日期的天數和原本不同，請重新申請。")
        if r["leave_type"] in NOTICE_DAYS and (start - date.today()).days < NOTICE_DAYS[r["leave_type"]]:
            raise ServiceError(f"{r['leave_type']}要在休假日 {NOTICE_DAYS[r['leave_type']]} 天前提出，這個日期來不及了。")
        dup = _own_overlap(conn, soldier_id, start, end, exclude_request_id=request_id)
        if dup:
            raise ServiceError(f"新日期和你的申請 #{dup['id']} 重疊了。")
        bad = _check_range(conn, _unit_of(conn, soldier_id), start, end, exclude_request_id=request_id)
        if bad:
            raise ServiceError(f"{'、'.join(bad)} 的人力現在也不夠了，請重新問我建議日期。")
        old = _range_text(r["start_date"], r["end_date"])
        conn.execute(
            "UPDATE leave_requests SET start_date=?, end_date=?, status='待審核', care_at=NULL, care_note=NULL, care_by=NULL, final_warned=0,"
            " alerted_handover=0, reminded_handover=0, reminded_deputy=0, reminded_start=0, reminded_return=0,"
            " reminded_return_eve=0, updated_at=datetime('now','localtime')"
            " WHERE id=?", (start.isoformat(), end.isoformat(), request_id))
        _event(conn, request_id, "改期（回覆 AI 主動提醒）")
    return f"已幫你把申請 #{request_id} 從 {old} 改到 {_range_text(start.isoformat(), end.isoformat())}，謝謝你的配合！行政人員審核後會再通知你。"


def proactive_list(status: str | None = None) -> list:
    conn = db.connect()
    sql = ("SELECT p.*, s.name, s.rank, u.name AS unit_name FROM proactive_alerts p"
           " JOIN soldiers s ON s.id=p.soldier_id JOIN units u ON u.id=s.unit_id")
    rows = conn.execute(sql + (" WHERE p.status=?" if status else "") + " ORDER BY p.status='待確認' DESC, p.id DESC",
                        (status,) if status else ()).fetchall()
    conn.close()
    return rows


def proactive_exists(key: str) -> bool:
    conn = db.connect()
    row = conn.execute("SELECT 1 FROM proactive_alerts WHERE dedupe_key=?", (key,)).fetchone()
    conn.close()
    return bool(row)


def proactive_add(item: dict) -> int | None:
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO proactive_alerts (kind, soldier_id, request_id, new_start, new_end, leave_type, situation,"
            " reason, message, source, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (item["kind"], item["soldier_id"], item.get("request_id"), item.get("new_start"), item.get("new_end"),
             item.get("leave_type"), item["situation"], item["reason"], item["message"], item["source"], item["key"]))
        return cur.lastrowid
    except Exception:  # 同一個情況已經提過了
        return None
    finally:
        conn.close()


def proactive_open(soldier_id: int):
    """這個人最近 3 天收到、還沒回覆的主動提醒（回覆「好」時要執行它）。"""
    conn = db.connect()
    row = conn.execute(
        "SELECT * FROM proactive_alerts WHERE soldier_id=? AND status='已發送' AND reply IS NULL"
        " AND decided_at >= datetime('now','localtime','-3 days') ORDER BY id DESC LIMIT 1", (soldier_id,)).fetchone()
    conn.close()
    return row


def proactive_reply(alert_id: int, reply: str) -> None:
    conn = db.connect()
    conn.execute("UPDATE proactive_alerts SET reply=? WHERE id=?", (reply, alert_id))
    conn.close()


def is_bound(soldier_id: int) -> bool:
    conn = db.connect()
    row = conn.execute("SELECT line_user_id FROM soldiers WHERE id=?", (soldier_id,)).fetchone()
    conn.close()
    return bool(row and row["line_user_id"])


def proactive_auto_sent_today() -> int:
    """今天 AI 已經自己發送幾則（每天有上限）。"""
    conn = db.connect()
    n = conn.execute("SELECT COUNT(*) FROM proactive_alerts WHERE sent_by='ai'"
                     " AND date(decided_at)=date('now','localtime')").fetchone()[0]
    conn.close()
    return n


def proactive_recent_dates(kind: str = "unused") -> set[str]:
    """待確認、或最近 3 天發出去的提醒已經推薦過的日期（推薦給不同人的日期要錯開）。"""
    conn = db.connect()
    rows = conn.execute(
        "SELECT new_start, new_end FROM proactive_alerts WHERE kind=? AND (status='待確認'"
        " OR (status='已發送' AND decided_at >= datetime('now','localtime','-3 days')))", (kind,)).fetchall()
    conn.close()
    return {r["new_start"] if r["new_start"] == r["new_end"] else f"{r['new_start']} ~ {r['new_end']}" for r in rows}


def proactive_decide(alert_id: int, send: bool, message: str = "", by: str = "admin") -> dict | None:
    """發送（可以先修改內容）或略過。by="admin"：行政人員確認；by="ai"：AI 自動發送（只限低風險的提醒）。
    發送後回傳這筆資料，讓 LINE 端設定「回覆好」的動作。"""
    with db.transaction() as conn:
        a = conn.execute("SELECT * FROM proactive_alerts WHERE id=?", (alert_id,)).fetchone()
        if not a:
            raise ServiceError("找不到這則提醒。")
        if a["status"] != "待確認":
            raise ServiceError(f"這則提醒已經{a['status']}。")
        if by == "ai" and a["kind"] != "unused":
            raise ServiceError("請別人改期的提醒，一定要行政人員確認才能發送。")
        if by != "ai":
            _forbid_self(conn, soldier_ids=[a["soldier_id"]], what="提醒")
        msg = (message or a["message"]).strip()
        conn.execute("UPDATE proactive_alerts SET status=?, message=?, decided_at=datetime('now','localtime'),"
                     " sent_by=?, decided_by=? WHERE id=?",
                     ("已發送" if send else "已略過", msg, by if send else None, None if by == "ai" else actor(), alert_id))
    if not send:
        return None
    a = dict(a)
    a["message"] = msg
    if a["kind"] == "shortage":
        tail = (f"\n\n👉 回覆「好」就幫你把申請 #{a['request_id']} 改到 {_range_text(a['new_start'], a['new_end'])}；"
                "回覆「不用」就維持原本的申請，由行政人員決定。")
    else:
        tail = (f"\n\n👉 回覆「好」就幫你建立 {_range_text(a['new_start'], a['new_end'])} 的{a['leave_type']}申請；"
                "想要其他日期，直接跟我說就可以。")
    notify(a["soldier_id"], "🤖 排休小助理主動提醒\n" + msg + tail)
    return a



# ---------- 行政人員：審核 ----------

def admin_list(status: str | None = None) -> list:
    conn = db.connect()
    sql = (
        "SELECT r.*, s.name, s.rank, s.role, s.adjust_count, u.name AS unit_name, d.name AS deputy_name"
        " FROM leave_requests r JOIN soldiers s ON s.id = r.soldier_id JOIN units u ON u.id = s.unit_id"
        " LEFT JOIN soldiers d ON d.id = r.deputy_id"
    )
    params: tuple = ()
    if status:
        sql += " WHERE r.status = ?"
        params = (status,)
    else:
        sql += " WHERE r.status != '草稿'"
    rows = conn.execute(sql + " ORDER BY r.id DESC", params).fetchall()  # 編號大到小：最新的申請在最上面
    out = []
    for r in rows:
        item = dict(r)
        item["conflict_days"] = (
            _check_range(conn, _unit_of(conn, r["soldier_id"]),
                         date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"]), r["id"])
            if r["status"] in ("待審核", "審核中") else []
        )
        out.append(item)
    conn.close()
    return out


def admin_detail(request_id: int) -> dict | None:
    conn = db.connect()
    r = conn.execute(
        "SELECT r.*, s.name, s.rank, s.role, s.unit_id, s.adjust_count, u.name AS unit_name, d.name AS deputy_name"
        " FROM leave_requests r JOIN soldiers s ON s.id = r.soldier_id JOIN units u ON u.id = s.unit_id"
        " LEFT JOIN soldiers d ON d.id = r.deputy_id WHERE r.id = ?",
        (request_id,),
    ).fetchone()
    if not r:
        conn.close()
        return None
    start, end = date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])
    days = []
    for d in _days(start, end):
        s = staffing_on(conn, r["unit_id"], d, exclude_request_id=r["id"])
        s["after"] = s["on_duty"] - 1
        s["short"] = s["after"] < s["min_on_duty"]
        days.append(s)
    conflict = any(x["short"] for x in days)
    fairness = []
    if conflict:
        # 公平性：同一天有衝突時，列出所有「還沒核准」的申請人，過去被調整次數少的排前面＝建議優先調整
        ids = {r["soldier_id"]: {"name": r["name"], "adjust_count": r["adjust_count"], "request_id": r["id"], "status": r["status"]}}
        for x in days:
            for p in x["on_leave"]:
                if p["status"] != "已核准":
                    ids.setdefault(p["soldier_id"], {"name": p["name"], "adjust_count": p["adjust_count"],
                                                     "request_id": p["id"], "status": p["status"]})
        fairness = sorted(ids.values(), key=lambda p: p["adjust_count"])
    alts = find_alternatives(conn, r["unit_id"], r["days"], start, soldier_id=r["soldier_id"]) if conflict else []
    events = conn.execute("SELECT * FROM request_events WHERE request_id=? ORDER BY id", (request_id,)).fetchall()
    conn.close()
    return {"r": r, "days": days, "conflict": conflict, "fairness": fairness, "alternatives": alts,
            "events": events, "deputies": deputy_candidates(request_id), "dep_check": deputy_check(request_id)}


def admin_decide(request_id: int, action: str, note: str = "") -> str:
    """action: review / approve / reject / return / adjust"""
    with db.transaction() as conn:
        _forbid_self(conn, request_ids=[request_id], what="休假申請")
        r = conn.execute("SELECT * FROM leave_requests WHERE id = ?", (request_id,)).fetchone()
        if not r:
            raise ServiceError("找不到申請。")
        if r["status"] not in ("待審核", "審核中"):
            raise ServiceError(f"這筆申請目前是「{r['status']}」，不能再審核。")
        if action == "review":
            new, msg, ev = "審核中", "行政人員正在審核。", "審核中"
        elif action == "approve":
            bal = conn.execute(
                "SELECT days_left FROM leave_balances WHERE soldier_id=? AND leave_type=?",
                (r["soldier_id"], r["leave_type"]),
            ).fetchone()
            if not bal or bal["days_left"] < r["days"]:
                raise ServiceError("假期餘額不足，無法核准。")
            conn.execute(
                "UPDATE leave_balances SET days_left = days_left - ? WHERE soldier_id=? AND leave_type=?",
                (r["days"], r["soldier_id"], r["leave_type"]),
            )
            new, msg, ev = "已核准", "已核准，祝休假愉快！休假前請完成工作交接，完成後回覆「交接完成」。", "核准"
        elif action == "reject":
            new, msg, ev = "已駁回", "未核准。", "駁回"
        elif action == "return":
            new, msg, ev = "退回補件", "請用原本的表單連結補件後重新送出。", "退回補件"
        elif action == "adjust":
            conn.execute("UPDATE soldiers SET adjust_count = adjust_count + 1 WHERE id=?", (r["soldier_id"],))
            new, msg, ev = "退回補件", "因單位留守人力不足，請改申請其他日期（可以先取消這筆再重新申請）。", "請他改期"
        else:
            raise ServiceError("未知的動作。")
        conn.execute(
            "UPDATE leave_requests SET status=?, admin_note=?, updated_at=datetime('now','localtime') WHERE id=?",
            (new, note.strip() or None, request_id),
        )
        _event(conn, request_id, ev)
    text = f"申請 #{request_id}（{r['leave_type']} {_range_text(r['start_date'], r['end_date'])}）狀態更新：{new}。{msg}"
    if note.strip():
        text += f"\n行政人員說明：{note.strip()}"
    if new == "退回補件" and r["form_token"]:
        text += f"\n補件連結：{BASE_URL}/apply/{r['form_token']}"
    notify(r["soldier_id"], text)
    return new


# ---------- 行政人員：排休方案 ----------

PLANS = {
    "first": ("方案 A：先申請先核准", "依送出時間排序，人力足夠就核准，不夠的請他改期。"),
    "fair": ("方案 B：公平優先", "過去被要求調整次數多的人優先核准，次數少的人優先改期，避免總是同一個人讓步。"),
}


def generate_plans(unit_id: int, start_date: str, end_date: str) -> list[dict]:
    start, end = _parse(start_date), _parse(end_date)
    conn = db.connect()
    unit = conn.execute("SELECT * FROM units WHERE id=?", (unit_id,)).fetchone()
    headcount = conn.execute("SELECT COUNT(*) FROM soldiers WHERE unit_id=?", (unit_id,)).fetchone()[0]
    max_off = headcount - unit["min_on_duty"]
    approved = conn.execute(
        "SELECT r.* FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id WHERE s.unit_id=?"
        " AND r.status='已核准' AND r.start_date <= ? AND r.end_date >= ?",
        (unit_id, end.isoformat(), start.isoformat())).fetchall()
    pending = conn.execute(
        "SELECT r.*, s.name, s.adjust_count FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id"
        " WHERE s.unit_id=? AND r.status IN ('待審核','審核中') AND r.start_date <= ? AND r.end_date >= ?",
        (unit_id, end.isoformat(), start.isoformat())).fetchall()

    plans = []
    for key, (name, desc) in PLANS.items():
        off: dict[str, int] = {}
        for r in approved:
            for d in _days(_parse(r["start_date"]), _parse(r["end_date"])):
                off[d.isoformat()] = off.get(d.isoformat(), 0) + 1
        if key == "first":
            order = sorted(pending, key=lambda r: (r["created_at"], r["id"]))
        else:
            order = sorted(pending, key=lambda r: (-r["adjust_count"], r["created_at"], r["id"]))
        ok, adjust = [], []
        for r in order:
            ds = [d.isoformat() for d in _days(_parse(r["start_date"]), _parse(r["end_date"]))]
            if all(off.get(d, 0) + 1 <= max_off for d in ds):
                for d in ds:
                    off[d] = off.get(d, 0) + 1
                ok.append(dict(r))
            else:
                item = dict(r)
                item["alternatives"] = find_alternatives(conn, unit_id, r["days"], _parse(r["start_date"]),
                                                         soldier_id=r["soldier_id"])
                adjust.append(item)
        counts = [a["adjust_count"] + 1 for a in adjust]
        plans.append({"key": key, "name": name, "desc": desc, "approve": ok, "adjust": adjust,
                      "max_adjust_count": max(counts) if counts else 0})
    conn.close()
    return plans


def pending_summary() -> dict:
    """各單位還沒審核（待審核、審核中）的申請：幾筆、日期範圍。排休方案沒東西可排時告訴行政人員該去哪找。"""
    conn = db.connect()
    rows = conn.execute(
        "SELECT u.id, u.name, COUNT(r.id) AS n, MIN(r.start_date) AS first, MAX(r.end_date) AS last"
        " FROM units u LEFT JOIN soldiers s ON s.unit_id=u.id"
        " LEFT JOIN leave_requests r ON r.soldier_id=s.id AND r.status IN ('待審核','審核中')"
        " GROUP BY u.id ORDER BY u.id").fetchall()
    drafts = conn.execute("SELECT COUNT(*) FROM leave_requests WHERE status='草稿'").fetchone()[0]
    conn.close()
    return {"units": [dict(r) for r in rows], "drafts": drafts}


def apply_plan(unit_id: int, start_date: str, end_date: str, key: str) -> str:
    plan = next((p for p in generate_plans(unit_id, start_date, end_date) if p["key"] == key), None)
    if not plan:
        raise ServiceError("找不到方案。")
    conn = db.connect()
    try:
        _forbid_self(conn, request_ids=[r["id"] for r in plan["approve"] + plan["adjust"]], what="休假申請（在這個方案裡）")
    finally:
        conn.close()
    for r in plan["approve"]:
        admin_decide(r["id"], "approve", f"依{plan['name']}核准")
    for r in plan["adjust"]:
        alts = "、".join(r["alternatives"]) or "請與行政人員討論"
        admin_decide(r["id"], "adjust", f"依{plan['name']}，人力不足請改期。可考慮：{alts}")
    return f"已套用{plan['name']}：核准 {len(plan['approve'])} 筆、請改期 {len(plan['adjust'])} 筆。"


# ---------- 行政人員帳號 ----------

def _check_admin_password(pw: str, pw2: str) -> None:
    if len(pw) < 8:
        raise ServiceError("密碼至少要 8 個字。")
    if pw != pw2:
        raise ServiceError("兩次輸入的密碼不一樣。")


def admin_login(name: str, password: str):
    conn = db.connect()
    a = conn.execute("SELECT * FROM admins WHERE name=? AND active=1", ((name or "").strip(),)).fetchone()
    conn.close()
    return a if a and auth.verify_password(password or "", a["pw_hash"]) else None


def admin_by_id(admin_id: int):
    conn = db.connect()
    a = conn.execute("SELECT * FROM admins WHERE id=? AND active=1", (admin_id,)).fetchone()
    conn.close()
    return a


def admins() -> list:
    conn = db.connect()
    rows = conn.execute(
        "SELECT a.id, a.name, a.active, a.role, a.created_by, a.created_at, a.line_user_id IS NOT NULL AS has_line, a.soldier_id,"
        " s.rank || ' ' || s.name AS soldier_label FROM admins a LEFT JOIN soldiers s ON s.id=a.soldier_id"
        " ORDER BY a.active DESC, a.role='主管' DESC, a.id").fetchall()
    conn.close()
    return rows


def add_admin(name: str, pw: str, pw2: str, soldier_id: int | None = None, role: str = "行政人員") -> str:
    _need_supervisor()
    if role not in ROLES:
        raise ServiceError("身分只能選主管或行政人員。")
    name = (name or "").strip()
    if not name or len(name) > 20:
        raise ServiceError("請輸入行政人員名稱（20 個字以內）。")
    _check_admin_password(pw, pw2)
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM admins WHERE name=?", (name,)).fetchone():
            raise ServiceError(f"已經有叫「{name}」的行政人員了。")
        if soldier_id and conn.execute("SELECT 1 FROM admins WHERE soldier_id=?", (soldier_id,)).fetchone():
            raise ServiceError("這位官兵已經設定給別的行政人員了。")
        conn.execute("INSERT INTO admins (name, pw_hash, created_by, soldier_id, role) VALUES (?,?,?,?,?)",
                     (name, auth.hash_password(pw), actor(), soldier_id or None, role))
    return f"已新增{role}「{name}」，請把密碼當面告訴他，登入時輸入名稱「{name}」和密碼。"


def set_admin_soldier(admin_id: int, soldier_id: int | None) -> str:
    """行政人員本人在官兵名單裡是誰：設定後，他自己的假、換休、問題、返營都只能由其他行政人員決定。
    只有主管能改，避免行政人員把自己的官兵身分清掉後核准自己的假。"""
    _need_supervisor()
    with db.transaction() as conn:
        a = conn.execute("SELECT * FROM admins WHERE id=?", (admin_id,)).fetchone()
        if not a:
            raise ServiceError("找不到這位行政人員。")
        if soldier_id:
            s = conn.execute("SELECT name, rank FROM soldiers WHERE id=?", (soldier_id,)).fetchone()
            if not s:
                raise ServiceError("找不到這位官兵。")
            other = conn.execute("SELECT name FROM admins WHERE soldier_id=? AND id!=?", (soldier_id, admin_id)).fetchone()
            if other:
                raise ServiceError(f"{s['rank']} {s['name']} 已經設定給行政人員「{other['name']}」了。")
        conn.execute("UPDATE admins SET soldier_id=? WHERE id=?", (soldier_id or None, admin_id))
    if not soldier_id:
        return f"已清除「{a['name']}」的官兵身分。"
    return f"已設定「{a['name']}」就是 {s['rank']} {s['name']}：他自己的假要由其他行政人員審核。"


QUOTA_TYPES = ("榮譽假", "慰勞假")  # 因人而異、由行政人員設定的假


def quota_map() -> dict:
    conn = db.connect()
    out: dict = {}
    for r in conn.execute(f"SELECT soldier_id, leave_type, days_left FROM leave_balances WHERE leave_type IN (?, ?)",
                          QUOTA_TYPES):
        out.setdefault(r["soldier_id"], {})[r["leave_type"]] = r["days_left"]
    conn.close()
    return out


def _apply_quota(conn, soldier_id: int, honor: int, comfort: int, reason: str = "",
                 dispute_id: int | None = None) -> list[str]:
    """寫入新天數，每個有變動的假別都留一筆紀錄（誰、何時、原本幾天、改成幾天、原因）。回傳變動說明。"""
    if not (0 <= honor <= 60 and 0 <= comfort <= 60):
        raise ServiceError("天數要在 0～60 天之間。")
    old = {r["leave_type"]: r["days_left"] for r in conn.execute(
        "SELECT leave_type, days_left FROM leave_balances WHERE soldier_id=? AND leave_type IN (?, ?)",
        (soldier_id, *QUOTA_TYPES))}
    changes = []
    for lt, days in zip(QUOTA_TYPES, (honor, comfort)):
        before = old.get(lt, 0)
        conn.execute("INSERT INTO leave_balances VALUES (?,?,?) ON CONFLICT(soldier_id, leave_type)"
                     " DO UPDATE SET days_left=excluded.days_left", (soldier_id, lt, days))
        if before != days:
            conn.execute("INSERT INTO quota_changes (soldier_id, leave_type, old_days, new_days, reason, changed_by,"
                         " dispute_id) VALUES (?,?,?,?,?,?,?)",
                         (soldier_id, lt, before, days, (reason or "").strip()[:200] or None, actor(), dispute_id))
            changes.append(f"{lt} {before} → {days} 天")
    conn.execute("UPDATE soldiers SET quota_set=1 WHERE id=?", (soldier_id,))
    conn.execute("UPDATE admin_alerts SET done=1 WHERE kind='quota' AND ref_id=?", (soldier_id,))
    return changes


def set_quota(soldier_id: int, honor: int, comfort: int, reason: str = "") -> str:
    """行政人員設定某人目前還有幾天榮譽假、慰勞假（自己的不能自己設），每次修改都要寫原因並留紀錄。"""
    if not (reason or "").strip():
        raise ServiceError("請填寫修改原因。")
    with db.transaction() as conn:
        _forbid_self(conn, soldier_ids=[soldier_id], what="假期天數")
        s = conn.execute("SELECT * FROM soldiers WHERE id=?", (soldier_id,)).fetchone()
        if not s:
            raise ServiceError("找不到這位官兵。")
        first = not s["quota_set"]
        changes = _apply_quota(conn, soldier_id, honor, comfort, reason)
    if not changes and not first:
        return f"{s['rank']} {s['name']} 的天數沒有變動。"
    why = f"\n原因：{reason.strip()}" if reason.strip() else ""
    notify(soldier_id, f"行政人員已{'設定' if first else '更新'}你的假期：榮譽假 {honor} 天、慰勞假 {comfort} 天。{why}"
                       "\n如果對天數有疑問，請輸入「假期疑問」。")
    return f"已設定 {s['rank']} {s['name']}：榮譽假 {honor} 天、慰勞假 {comfort} 天（{actor() or '行政人員'}）。"


def quota_changes(soldier_id: int | None = None, limit: int = 200) -> list:
    conn = db.connect()
    rows = conn.execute(
        "SELECT c.*, s.name, s.rank, u.name AS unit_name FROM quota_changes c JOIN soldiers s ON s.id=c.soldier_id"
        " JOIN units u ON u.id=s.unit_id" + (" WHERE c.soldier_id=?" if soldier_id else "") +
        " ORDER BY c.id DESC LIMIT ?", ((soldier_id, limit) if soldier_id else (limit,))).fetchall()
    conn.close()
    return rows


# ---------- 官兵對假期天數有疑問：行政人員 → （被駁回再轉）主管 ----------

QUOTA_LINK_MINUTES = 30
DISPUTE_OPEN = ("待行政人員處理", "待主管處理")


def notify_supervisors(message: str, exclude_soldier: int | None = None, exclude_admin: str | None = None) -> int:
    """只推播給主管（自己的疑問不推給自己；第一關駁回的人不再當第二關）。"""
    conn = db.connect()
    targets = [r["line_user_id"] for r in conn.execute(
        "SELECT line_user_id FROM admins WHERE active=1 AND role='主管' AND line_user_id IS NOT NULL"
        " AND (soldier_id IS NULL OR soldier_id<>?) AND name<>?", (exclude_soldier or 0, exclude_admin or ""))]
    conn.execute("INSERT INTO admin_notifications (message, sent_to) VALUES (?, ?)", ("【主管】" + message, len(targets)))
    conn.close()
    for t in targets:
        if not t.startswith("dev-"):
            line_api.push(t, message, admin=True)
    return len(targets)


def create_quota_link(soldier_id: int) -> str:
    token = secrets.token_urlsafe(24)
    with db.transaction() as conn:
        conn.execute("DELETE FROM quota_links WHERE created_at < datetime('now','localtime','-1 day')")
        conn.execute("INSERT INTO quota_links (token, soldier_id) VALUES (?,?)", (token, soldier_id))
    return f"{BASE_URL}/quota/{token}"


def quota_link_soldier(token: str):
    conn = db.connect()
    row = conn.execute("SELECT s.*, u.name AS unit_name FROM quota_links l JOIN soldiers s ON s.id=l.soldier_id"
                       " JOIN units u ON u.id=s.unit_id WHERE l.token=? AND l.created_at >= datetime('now','localtime',?)",
                       (token, f"-{QUOTA_LINK_MINUTES} minutes")).fetchone()
    conn.close()
    return row


def my_disputes(soldier_id: int) -> list:
    conn = db.connect()
    rows = conn.execute("SELECT * FROM quota_disputes WHERE soldier_id=? ORDER BY id DESC LIMIT 10",
                        (soldier_id,)).fetchall()
    conn.close()
    return rows


def _responsible_admin(conn, soldier_id: int):
    """最後修改（或當初填寫）這個人天數的行政人員；找不到、已停用或就是本人時回傳 None。"""
    return conn.execute(
        "SELECT a.* FROM quota_changes c JOIN admins a ON a.name=c.changed_by"
        " WHERE c.soldier_id=? AND a.active=1 AND (a.soldier_id IS NULL OR a.soldier_id<>?)"
        " ORDER BY c.id DESC LIMIT 1", (soldier_id, soldier_id)).fetchone()


def _other_admin(conn, soldier_id: int):
    """當事人自己也是行政人員、又沒有其他人改過他的天數時：交給另一位行政人員
    （優先「行政人員」、再來有綁 LINE 的，最後才是主管），不能交給他自己。"""
    if not conn.execute("SELECT 1 FROM admins WHERE soldier_id=? AND active=1", (soldier_id,)).fetchone():
        return None
    return conn.execute(
        "SELECT * FROM admins WHERE active=1 AND (soldier_id IS NULL OR soldier_id<>?)"
        " ORDER BY (role='行政人員') DESC, (line_user_id IS NOT NULL) DESC, id LIMIT 1", (soldier_id,)).fetchone()


def create_dispute(soldier_id: int, question: str) -> str:
    question = (question or "").strip()
    if not question:
        raise ServiceError("請寫下你對天數有什麼疑問。")
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM quota_disputes WHERE soldier_id=? AND status IN (?,?,?)",
                        (soldier_id, *DISPUTE_OPEN, "行政人員駁回")).fetchone():
            raise ServiceError("你已經有一則疑問還在處理中，處理完才能再送新的。")
        s = conn.execute("SELECT * FROM soldiers WHERE id=?", (soldier_id,)).fetchone()
        resp = _responsible_admin(conn, soldier_id)
        owner = resp or _other_admin(conn, soldier_id)
        did = conn.execute("INSERT INTO quota_disputes (soldier_id, question, assigned_admin) VALUES (?,?,?)",
                           (soldier_id, question[:500], owner["name"] if owner else None)).lastrowid
        _alert(conn, "quota_q", f"{s['rank']} {s['name']} 對假期天數有疑問（#{did}）"
                                + (f"，由 {owner['name']} 處理" if owner else ""), did)
    msg = (f"❓ {s['rank']} {s['name']} 對自己的假期天數有疑問（#{did}）：\n{question[:200]}\n"
           + (("他的天數是你填寫或最後修改的，請你處理：" if resp
                else "他本人也是行政人員，不能自己處理，請你處理：") if owner else "") + f"{BASE_URL}/admin/quota")
    if owner:
        conn = db.connect()
        conn.execute("INSERT INTO admin_notifications (message, sent_to) VALUES (?, ?)",
                     (f"【給 {owner['name']}】" + msg, 1 if owner["line_user_id"] else 0))
        conn.close()
        if owner["line_user_id"] and not owner["line_user_id"].startswith("dev-"):
            line_api.push(owner["line_user_id"], msg, admin=True)
        return (f"已送出（#{did}），會由{'幫你設定天數的' if resp else '其他'}行政人員 {owner['name']} 處理，"
                "處理後會用 LINE 通知你。")
    notify_admins(msg, exclude_soldier=soldier_id)  # 沒有修改紀錄（例如系統建立的名單）：送給所有行政人員
    return f"已送出（#{did}），行政人員處理後會用 LINE 通知你。"


def escalate_dispute(soldier_id: int, dispute_id: int, note: str = "") -> str:
    with db.transaction() as conn:
        d = conn.execute("SELECT * FROM quota_disputes WHERE id=? AND soldier_id=?", (dispute_id, soldier_id)).fetchone()
        if not d:
            raise ServiceError("找不到這則疑問。")
        if d["status"] != "行政人員駁回":
            raise ServiceError("只有被行政人員駁回的疑問才能轉給主管。")
        conn.execute("UPDATE quota_disputes SET status='待主管處理', escalate_note=?, escalated_at=datetime('now','localtime')"
                     " WHERE id=?", ((note or "").strip()[:500] or None, dispute_id))
        _alert(conn, "quota_q", f"假期天數疑問 #{dispute_id} 已轉給主管", dispute_id)
        s = conn.execute("SELECT * FROM soldiers WHERE id=?", (soldier_id,)).fetchone()
    extra = f"\n補充：{note.strip()[:200]}" if (note or "").strip() else ""
    n = notify_supervisors(f"⬆️ {s['rank']} {s['name']} 的假期天數疑問（#{dispute_id}）被行政人員駁回後，轉給主管處理。\n"
                           f"疑問：{d['question'][:200]}\n行政人員回覆：{d['admin_reply'] or ''}{extra}\n"
                           f"請到後台處理：{BASE_URL}/admin/quota", exclude_soldier=soldier_id,
                           exclude_admin=d["admin_by"])
    return f"已轉給主管（#{dispute_id}），主管處理後會用 LINE 通知你。" + ("" if n else "（主管的 LINE 還沒綁定，主管會在後台看到）")


def handle_dispute(dispute_id: int, action: str, reply: str, honor: int = 0, comfort: int = 0) -> str:
    """行政人員（第一關）或主管（第二關）處理疑問：action = adjust（調整天數）或 reject（駁回，無需更改）。"""
    reply = (reply or "").strip()
    if action not in ("adjust", "reject"):
        raise ServiceError("不明的動作。")
    if action == "reject" and not reply:
        raise ServiceError("駁回要寫原因，讓官兵知道為什麼不用改。")
    with db.transaction() as conn:
        d = conn.execute("SELECT * FROM quota_disputes WHERE id=?", (dispute_id,)).fetchone()
        if not d or d["status"] not in DISPUTE_OPEN:
            raise ServiceError("這則疑問已經處理過了。")
        sup = d["status"] == "待主管處理"
        if sup and ACTOR_ROLE.get() != "主管":
            raise ServiceError("這則疑問已轉給主管，只有主管可以處理。")
        if sup and d["admin_by"] == actor():
            raise ServiceError("第一關是你駁回的，轉給主管後要由其他主管處理。")
        if not sup and d["assigned_admin"] and d["assigned_admin"] != actor() and conn.execute(
                "SELECT 1 FROM admins WHERE name=? AND active=1", (d["assigned_admin"],)).fetchone():
            raise ServiceError(f"這則疑問由行政人員 {d['assigned_admin']} 處理（他填寫或最後修改了這個人的天數）。")
        _forbid_self(conn, soldier_ids=[d["soldier_id"]], what="假期天數疑問")
        who = "主管" if sup else "行政人員"
        cols = "sup_reply=?, sup_by=?, sup_at=datetime('now','localtime')" if sup else \
               "admin_reply=?, admin_by=?, admin_at=datetime('now','localtime')"
        if action == "adjust":
            changes = _apply_quota(conn, d["soldier_id"], honor, comfort, reply or f"假期疑問 #{dispute_id}", dispute_id)
            status = "已調整"
        else:
            changes, status = [], ("主管駁回" if sup else "行政人員駁回")
        conn.execute(f"UPDATE quota_disputes SET status=?, {cols} WHERE id=?", (status, reply or None, actor(), dispute_id))
        conn.execute("UPDATE admin_alerts SET done=1 WHERE kind='quota_q' AND ref_id=?", (dispute_id,))
    why = f"\n說明：{reply}" if reply else ""
    if action == "adjust":
        msg = (f"{who}已處理你的假期天數疑問（#{dispute_id}），天數已調整："
               f"{'、'.join(changes) or '天數不變'}。現在：榮譽假 {honor} 天、慰勞假 {comfort} 天。{why}")
    elif sup:
        msg = f"主管看過你的假期天數疑問（#{dispute_id}），決定維持原本天數，不做更改。{why}"
    else:
        msg = (f"行政人員看過你的假期天數疑問（#{dispute_id}），認為天數沒有問題，不做更改。{why}\n"
               "如果你還是覺得有問題，可以輸入「假期疑問」打開頁面，按「轉給主管」。")
    notify(d["soldier_id"], msg)
    return f"疑問 #{dispute_id}：{status}（{actor() or who}）。"


def disputes_for_admin() -> list:
    conn = db.connect()
    rows = conn.execute(
        "SELECT d.*, s.name, s.rank, u.name AS unit_name FROM quota_disputes d JOIN soldiers s ON s.id=d.soldier_id"
        " JOIN units u ON u.id=s.unit_id ORDER BY d.status NOT IN ('待行政人員處理','待主管處理'), d.id DESC LIMIT 100"
    ).fetchall()
    conn.close()
    return rows


def soldier_options() -> list:
    conn = db.connect()
    rows = conn.execute("SELECT s.id, s.rank, s.name, u.name AS unit_name FROM soldiers s JOIN units u ON u.id=s.unit_id"
                        " ORDER BY u.id, s.id").fetchall()
    conn.close()
    return rows


def set_admin_role(admin_id: int, role: str, me_id: int) -> str:
    _need_supervisor()
    if role not in ROLES:
        raise ServiceError("身分只能選主管或行政人員。")
    with db.transaction() as conn:
        a = conn.execute("SELECT * FROM admins WHERE id=?", (admin_id,)).fetchone()
        if not a:
            raise ServiceError("找不到這位行政人員。")
        if role != "主管" and a["role"] == "主管" and conn.execute(
                "SELECT COUNT(*) FROM admins WHERE role='主管' AND active=1").fetchone()[0] <= 1:
            raise ServiceError("至少要留一位主管。")
        conn.execute("UPDATE admins SET role=? WHERE id=?", (role, admin_id))
    return f"已把「{a['name']}」設為{role}。"


def set_admin_active(admin_id: int, active: bool, me_id: int) -> str:
    _need_supervisor()
    with db.transaction() as conn:
        a = conn.execute("SELECT * FROM admins WHERE id=?", (admin_id,)).fetchone()
        if not a:
            raise ServiceError("找不到這位行政人員。")
        if not active:
            if admin_id == me_id:
                raise ServiceError("不能停用自己的帳號。")
            if conn.execute("SELECT COUNT(*) FROM admins WHERE active=1").fetchone()[0] <= 1:
                raise ServiceError("至少要留一位可以登入的行政人員。")
            if a["role"] == "主管" and conn.execute(
                    "SELECT COUNT(*) FROM admins WHERE role='主管' AND active=1").fetchone()[0] <= 1:
                raise ServiceError("至少要留一位主管。")
        conn.execute("UPDATE admins SET active=? WHERE id=?", (1 if active else 0, admin_id))
    return f"已{'恢復' if active else '停用'}「{a['name']}」的帳號。"


def change_admin_password(admin_id: int, old: str, pw: str, pw2: str) -> str:
    _check_admin_password(pw, pw2)
    with db.transaction() as conn:
        a = conn.execute("SELECT * FROM admins WHERE id=?", (admin_id,)).fetchone()
        if not a or not auth.verify_password(old or "", a["pw_hash"]):
            raise ServiceError("原本的密碼不對。")
        conn.execute("UPDATE admins SET pw_hash=? WHERE id=?", (auth.hash_password(pw), admin_id))
    return "密碼已更新，請用新密碼重新登入。"


# ---------- 返營回報（官兵回覆「已返營」；收假時間過了沒回報的列給行政人員確認） ----------

def return_deadline(end_date: str) -> datetime:
    h, m = (int(x) for x in RETURN_TIME.split(":"))
    return datetime.combine(_parse(end_date), datetime.min.time()).replace(hour=h, minute=m)


def report_return(soldier_id: int, now: datetime | None = None) -> str:
    now = now or datetime.now()
    today = now.date()
    with db.transaction() as conn:
        r = conn.execute(  # 休假中或剛收假（收假隔天內）且還沒回報的
            "SELECT * FROM leave_requests WHERE soldier_id=? AND status='已核准' AND returned_at IS NULL"
            " AND start_date <= ? AND end_date >= ? ORDER BY end_date DESC LIMIT 1",
            (soldier_id, today.isoformat(), (today - timedelta(days=1)).isoformat())).fetchone()
        if not r:
            done = conn.execute(
                "SELECT returned_at FROM leave_requests WHERE soldier_id=? AND returned_at IS NOT NULL"
                " AND end_date >= ? ORDER BY end_date DESC LIMIT 1",
                (soldier_id, (today - timedelta(days=1)).isoformat())).fetchone()
            if done:
                return f"你已經在 {done['returned_at']} 回報過返營了，辛苦了！"
            raise ServiceError("你目前沒有正在休的假，不用回報返營。")
        at = now.strftime("%Y-%m-%d %H:%M")
        late = now > return_deadline(r["end_date"])
        conn.execute("UPDATE leave_requests SET returned_at=? WHERE id=?", (at, r["id"]))
        _event(conn, r["id"], "本人回報已返營" + ("（超過收假時間）" if late else ""))
        conn.execute("UPDATE admin_alerts SET done=1 WHERE kind='no_return' AND ref_id=?", (r["id"],))
    if late:
        return (f"已記錄你在 {at} 返營。已經超過收假時間（{r['end_date']} {RETURN_TIME}），"
                "行政人員會看到這筆紀錄，如有原因請直接跟幹部說明。")
    return f"已記錄你在 {at} 返營，辛苦了！"


def unreported_returns(now: datetime | None = None) -> list:
    """收假時間已過、本人沒回報、行政人員也還沒確認的（最近 7 天）。"""
    now = now or datetime.now()
    conn = db.connect()
    rows = conn.execute(
        "SELECT r.id, r.start_date, r.end_date, r.soldier_id, s.name, s.rank, u.name AS unit_name"
        " FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id JOIN units u ON u.id=s.unit_id"
        " WHERE r.status='已核准' AND r.returned_at IS NULL AND r.return_checked_at IS NULL"
        " AND r.end_date BETWEEN ? AND ? ORDER BY r.end_date",
        ((now.date() - timedelta(days=7)).isoformat(), now.date().isoformat())).fetchall()
    conn.close()
    return [dict(r, deadline=return_deadline(r["end_date"]).strftime("%m-%d %H:%M"))
            for r in rows if now > return_deadline(r["end_date"])]


def check_return(request_id: int, note: str = "") -> str:
    """行政人員確認返營狀況（例如已當面點名、延誤返營），記下是誰確認的。"""
    note = (note or "").strip()[:200]
    with db.transaction() as conn:
        r = conn.execute("SELECT r.*, s.name FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id WHERE r.id=?",
                         (request_id,)).fetchone()
        if not r:
            raise ServiceError("找不到申請。")
        if r["return_checked_at"]:
            raise ServiceError(f"{r['return_checked_by']} 已經在 {r['return_checked_at']} 確認過了。")
        _forbid_self(conn, soldier_ids=[r["soldier_id"]], what="返營")
        conn.execute("UPDATE leave_requests SET return_checked_at=datetime('now','localtime'), return_checked_by=?,"
                     " return_note=? WHERE id=?", (actor(), note or None, request_id))
        _event(conn, request_id, "行政人員確認返營" + (f"：{note}" if note else ""))
        conn.execute("UPDATE admin_alerts SET done=1 WHERE kind='no_return' AND ref_id=?", (request_id,))
    return f"已記錄 {actor() or '行政人員'} 確認 {r['name']} 的返營狀況。"


def run_return_check(now: datetime | None = None) -> int:
    """收假時間一過，沒回報的各留一筆待辦給行政人員（每筆只留一次）。"""
    new = []
    with db.transaction() as conn:
        for r in unreported_returns(now):
            if not conn.execute("SELECT 1 FROM admin_alerts WHERE kind='no_return' AND ref_id=?", (r["id"],)).fetchone():
                _alert(conn, "no_return", f"申請 #{r['id']}（{r['name']}）收假時間 {r['deadline']} 已過，還沒回報返營", r["id"])
                new.append(r)
    if new:  # 這一批合成一則推播，每個人一個「確認返營」按鈕
        notify_admins("🔔 收假時間已過、還沒回報返營：\n"
                      + "\n".join(f"・#{r['id']} {r['unit_name']} {r['rank']} {r['name']}（收假 {r['deadline']}）" for r in new)
                      + "\n確認他已到營後按下方按鈕（或回覆「確認返營 編號 狀況」，例如「確認返營 12 延誤 30 分鐘」）。",
                      quick=[(f"確認返營 #{r['id']} {r['name']}", f"確認返營 {r['id']}") for r in new])
    return len(new)


# ---------- 資料庫備份 ----------

def backup_db(today: date | None = None, force: bool = False) -> dict:
    """把資料庫完整複製一份到 BACKUP_DIR（每天一份，保留 BACKUP_KEEP_DAYS 天），證明文件也一起複製。"""
    import shutil
    import sqlite3
    from .config import BACKUP_DIR, BACKUP_KEEP_DAYS, DB_PATH, UPLOAD_DIR
    today = today or date.today()
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    target = BACKUP_DIR / f"leave-{today.strftime('%Y%m%d')}.db"
    made = False
    if force or not target.exists():
        tmp = target.with_suffix(".tmp")
        src, dst = sqlite3.connect(DB_PATH), sqlite3.connect(tmp)
        try:
            src.backup(dst)  # 用 SQLite 的備份功能，伺服器在寫資料時也能安全複製
        finally:
            dst.close()
            src.close()
        try:
            tmp.replace(target)
        except PermissionError:  # 今天那份正被別的程式開著：另存一份有時間的
            target = BACKUP_DIR / f"leave-{today.strftime('%Y%m%d')}-{datetime.now().strftime('%H%M%S')}.db"
            tmp.replace(target)
        made = True
    up = BACKUP_DIR / "uploads"
    up.mkdir(exist_ok=True)
    for f in UPLOAD_DIR.iterdir():
        if f.is_file() and not (up / f.name).exists():
            shutil.copy2(f, up / f.name)
    cutoff = (today - timedelta(days=BACKUP_KEEP_DAYS)).strftime("%Y%m%d")
    for old in BACKUP_DIR.glob("leave-*.db"):
        if old.stem[6:14] < cutoff:
            old.unlink()
    return {"made": made, "file": str(target), "dir": str(BACKUP_DIR)}


DOWNTIME_ALERT_MINUTES = 60  # 停擺超過這麼久，恢復後通知行政人員


def _hm(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return (f"{h} 小時" if h else "") + (f" {m} 分" if m else "") if h or m else "0 分"


def check_downtime(now: datetime | None = None) -> dict | None:
    """排程每 10 分鐘呼叫一次：記下「系統還活著」；如果距離上次超過 DOWNTIME_ALERT_MINUTES，
    代表中間停擺了（電腦睡眠、關機、斷網或程式沒在跑），記錄下來並推播告訴行政人員。"""
    now = now or datetime.now()
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    with db.transaction() as conn:
        row = conn.execute("SELECT last_at FROM heartbeat WHERE id=1").fetchone()
        conn.execute("INSERT INTO heartbeat (id, last_at) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET last_at=excluded.last_at",
                     (stamp,))
        if not row:
            return None
        last = datetime.strptime(row["last_at"], "%Y-%m-%d %H:%M:%S")
        minutes = int((now - last).total_seconds() // 60)
        if minutes < DOWNTIME_ALERT_MINUTES:
            return None
        did = conn.execute("INSERT INTO downtimes (start_at, end_at, minutes) VALUES (?,?,?)",
                           (row["last_at"][:16], stamp[:16], minutes)).lastrowid
    missed = []
    t = last
    while t < now and len(missed) < 6:  # 停擺期間錯過的固定工作
        for hm, what in ((f"{HANDOVER_DEADLINE_LABEL()}", "未交接自動取消"), (FINAL_WARN_TIME, "交接最後警告"),
                         (DIGEST_TIME, "行政待辦摘要")):
            h, m = (int(x) for x in hm.split(":"))
            at = t.replace(hour=h, minute=m, second=0, microsecond=0)
            if last < at < now and (at, what) not in missed:
                missed.append((at, what))
        t += timedelta(days=1)
    missed.sort()
    lines = "\n".join(f"・{a.strftime('%m/%d %H:%M')} {w}" for a, w in missed[:6])
    msg = (f"⚠️ 排休小助理曾經停擺 {_hm(minutes)}（{row['last_at'][5:16]} ～ {stamp[5:16]}），"
           "可能是電腦睡眠、關機或斷網，現在已經恢復。\n"
           "這段時間官兵傳的 LINE 訊息沒有被回覆，請提醒有需要的人重新傳一次。"
           + (f"\n停擺期間錯過的排程：\n{lines}\n（待辦摘要和交接警告恢復後會補發；"
              "自動取消如果已經過了放假時間就不會再執行，請行政人員自己確認那幾天的交接）" if lines else ""))
    notify_admins(msg)
    with db.transaction() as conn:
        conn.execute("UPDATE downtimes SET notified=1 WHERE id=?", (did,))
    return {"minutes": minutes, "message": msg}


def HANDOVER_DEADLINE_LABEL() -> str:
    h, m = (int(x) for x in LEAVE_START_TIME.split(":"))
    t = datetime(2000, 1, 2, h, m) - timedelta(hours=HANDOVER_CANCEL_HOURS)
    return t.strftime("%H:%M")


def recent_downtimes(limit: int = 10) -> list:
    conn = db.connect()
    rows = conn.execute("SELECT * FROM downtimes ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return rows


def backup_status() -> dict:
    from .config import BACKUP_DIR, BACKUP_KEEP_DAYS
    files = sorted(BACKUP_DIR.glob("leave-*.db")) if BACKUP_DIR.exists() else []
    last = files[-1] if files else None
    return {"downtimes": recent_downtimes(), "dir": str(BACKUP_DIR), "keep": BACKUP_KEEP_DAYS, "count": len(files),
            "last": last.name if last else None,
            "last_time": datetime.fromtimestamp(last.stat().st_mtime).strftime("%Y-%m-%d %H:%M") if last else None}


# ---------- 行政人員：總覽、行事曆、人員 ----------

def dashboard() -> dict:
    conn = db.connect()
    pending = conn.execute("SELECT COUNT(*) FROM leave_requests WHERE status IN ('待審核','審核中')").fetchone()[0]
    swaps = conn.execute("SELECT COUNT(*) FROM swaps WHERE status='待主管核准'").fetchone()[0]
    inquiries = conn.execute("SELECT COUNT(*) FROM inquiries WHERE status='待回覆'").fetchone()[0]
    proactive = conn.execute("SELECT COUNT(*) FROM proactive_alerts WHERE status='待確認'").fetchone()[0]
    alerts = conn.execute("SELECT * FROM admin_alerts WHERE done=0 AND kind='no_deputy' ORDER BY id DESC").fetchall()
    shortages = []
    for u in conn.execute("SELECT * FROM units ORDER BY id").fetchall():
        for i in range(14):
            d = date.today() + timedelta(days=i)
            s = staffing_on(conn, u["id"], d)
            if s["on_duty"] < s["min_on_duty"]:
                shortages.append({"unit": u["name"], "unit_id": u["id"], "date": s["date"],
                                  "on_duty": s["on_duty"], "min": s["min_on_duty"]})
    no_deputy = conn.execute(
        "SELECT r.id, r.start_date, r.end_date, s.name FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id"
        " WHERE r.status='已核准' AND r.deputy_id IS NULL AND r.start_date BETWEEN ? AND ? ORDER BY r.start_date",
        (date.today().isoformat(), (date.today() + timedelta(days=7)).isoformat())).fetchall()
    no_handover = conn.execute(  # 明天（或已經）開始休假、還沒交接
        "SELECT r.id, r.soldier_id, r.start_date, r.end_date, r.care_at, r.care_note, r.care_by, s.name, d.name AS deputy FROM leave_requests r"
        " JOIN soldiers s ON s.id=r.soldier_id LEFT JOIN soldiers d ON d.id=r.deputy_id"
        " WHERE r.status='已核准' AND r.handover_done=0 AND r.start_date <= ? AND r.end_date >= ? ORDER BY r.start_date",
        ((date.today() + timedelta(days=1)).isoformat(), date.today().isoformat())).fetchall()
    no_handover = [{**dict(r), "deadline": handover_deadline(r["start_date"]).strftime("%m-%d %H:%M"),
                    "can_cancel": datetime.now() < handover_deadline(r["start_date"])} for r in no_handover]
    cancelled = conn.execute(  # 最近 7 天因沒交接被自動取消的
        "SELECT r.id, r.start_date, r.end_date, s.name FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id"
        " JOIN request_events e ON e.request_id=r.id AND e.action='系統自動取消：未完成交接'"
        " WHERE e.created_at >= datetime('now','localtime','-7 days') ORDER BY e.id DESC").fetchall()
    conn.close()
    return {"pending": pending, "swaps": swaps, "inquiries": inquiries, "proactive": proactive, "alerts": alerts,
            "shortages": shortages, "no_deputy": no_deputy, "no_handover": no_handover,
            "handover_cancelled": cancelled, "no_return": unreported_returns(), "restores": pending_restores()}


def all_soldiers() -> list:
    conn = db.connect()
    rows = conn.execute(
        "SELECT s.*, u.name AS unit_name FROM soldiers s JOIN units u ON u.id = s.unit_id ORDER BY s.id"
    ).fetchall()
    conn.close()
    return rows


def units() -> list:
    conn = db.connect()
    rows = conn.execute("SELECT * FROM units ORDER BY id").fetchall()
    conn.close()
    return rows


# ---------- 成效指標（報告第 6 點） ----------

def record_interaction(soldier_id: int | None, function: str, latency_ms: int, mode: str) -> None:
    conn = db.connect()
    conn.execute("INSERT INTO interactions (soldier_id, function, latency_ms, mode) VALUES (?,?,?,?)",
                 (soldier_id, function, latency_ms, mode))
    conn.close()


def metrics() -> dict:
    conn = db.connect()
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]
    since = (date.today() - timedelta(days=30)).isoformat()

    # 1. 查詢效率：機器人回覆平均耗時
    by_func = conn.execute(
        "SELECT function, COUNT(*) AS n, AVG(latency_ms) AS avg_ms FROM interactions WHERE created_at >= ?"
        " GROUP BY function ORDER BY n DESC", (since,)).fetchall()
    total_msgs = q("SELECT COUNT(*) FROM interactions WHERE created_at >= ?", since)
    avg_ms = q("SELECT AVG(latency_ms) FROM interactions WHERE created_at >= ?", since) or 0

    # 2. 申請完整度：退件比例
    submitted = q("SELECT COUNT(*) FROM request_events WHERE action='送出'")
    returned = q("SELECT COUNT(*) FROM request_events WHERE action='退回補件'")

    # 3. 排程效率：從送出到審核完成的平均時間
    durations = []
    for row in conn.execute(
        "SELECT e1.created_at AS s, MIN(e2.created_at) AS d FROM request_events e1 JOIN request_events e2"
        " ON e2.request_id=e1.request_id AND e2.action IN ('核准','駁回','退回補件','請他改期') AND e2.id > e1.id"
        " WHERE e1.action='送出' GROUP BY e1.id"):
        try:
            durations.append((datetime.fromisoformat(row["d"]) - datetime.fromisoformat(row["s"])).total_seconds() / 3600)
        except (TypeError, ValueError):
            pass

    # 4. 排程公平性：被要求調整次數的分布
    adj = [r[0] for r in conn.execute("SELECT adjust_count FROM soldiers")]

    # 5. 使用便利性：持續使用人數、平均幾則訊息完成一次申請
    active_users = q("SELECT COUNT(DISTINCT soldier_id) FROM interactions WHERE created_at >= ?", since)
    bound = q("SELECT COUNT(*) FROM soldiers WHERE line_user_id IS NOT NULL")
    applications = q("SELECT COUNT(*) FROM interactions WHERE function='apply_leave' AND created_at >= ?", since)
    ai_ratio = q("SELECT AVG(mode='ai') FROM interactions WHERE created_at >= ?", since) or 0
    conn.close()
    return {
        "total_msgs": total_msgs, "avg_sec": round(avg_ms / 1000, 1), "by_func": by_func,
        "submitted": submitted, "returned": returned,
        "return_rate": round(returned / submitted * 100, 1) if submitted else 0,
        "review_hours": round(statistics.mean(durations), 1) if durations else None, "reviewed": len(durations),
        "adj_max": max(adj) if adj else 0, "adj_avg": round(statistics.mean(adj), 2) if adj else 0,
        "adj_stdev": round(statistics.pstdev(adj), 2) if adj else 0,
        "adj_dist": sorted({c: adj.count(c) for c in set(adj)}.items()),
        "active_users": active_users, "bound": bound,
        "msgs_per_app": round(total_msgs / applications, 1) if applications else None,
        "ai_ratio": round(ai_ratio * 100),
    }


# ---------- 國定假日 ----------

WEEKDAY_NAMES = "一二三四五六日"


def holiday_map(start: date, end: date, conn=None) -> dict:
    """start～end 之間的國定假日：{日期: 名稱}"""
    own = conn is None
    conn = conn or db.connect()
    rows = conn.execute("SELECT day, name FROM holidays WHERE day BETWEEN ? AND ?",
                        (start.isoformat(), end.isoformat())).fetchall()
    if own:
        conn.close()
    return {date.fromisoformat(r["day"]): r["name"] for r in rows}


def holiday_set(days) -> set:
    days = list(days)
    return set(holiday_map(min(days), max(days))) if days else set()


def holidays_list(year: int | None = None) -> list:
    conn = db.connect()
    if year:
        rows = conn.execute("SELECT * FROM holidays WHERE day LIKE ? ORDER BY day", (f"{year}-%",)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM holidays ORDER BY day").fetchall()
    conn.close()
    return [{**dict(r), "weekday": WEEKDAY_NAMES[date.fromisoformat(r["day"]).weekday()]} for r in rows]


def add_holiday(day: str, name: str) -> str:
    _need_supervisor("只有主管可以修改國定假日。")
    d = _parse(day)
    name = (name or "").strip()
    if not name or len(name) > 20:
        raise ServiceError("請填寫假日名稱（20 字以內）。")
    with db.transaction() as conn:
        conn.execute("INSERT INTO holidays (day, name, added_by) VALUES (?,?,?)"
                     " ON CONFLICT(day) DO UPDATE SET name=excluded.name, added_by=excluded.added_by",
                     (d.isoformat(), name, actor()))
    return f"已設定 {d.isoformat()}（{WEEKDAY_NAMES[d.weekday()]}）為「{name}」。"


def remove_holiday(day: str) -> str:
    _need_supervisor("只有主管可以修改國定假日。")
    d = _parse(day)
    with db.transaction() as conn:
        n = conn.execute("DELETE FROM holidays WHERE day=?", (d.isoformat(),)).rowcount
    if not n:
        raise ServiceError(f"{d.isoformat()} 不是國定假日。")
    return f"已移除 {d.isoformat()} 的國定假日。"


# ---------- 排休月曆 ----------

def _month(ym: str | None) -> date:
    try:
        y, m = (int(x) for x in (ym or "").split("-"))
        return date(y, m, 1)
    except (ValueError, TypeError):
        return date.today().replace(day=1)


def _month_end(first: date) -> date:
    return (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def month_calendar(unit_id: int, ym: str | None = None) -> dict:
    """一個月的月曆：每天誰休假、留守人力、國定假日。"""
    first = _month(ym)
    last = _month_end(first)
    start = first - timedelta(days=first.weekday())
    end = last + timedelta(days=6 - last.weekday())
    conn = db.connect()
    hol = holiday_map(start, end, conn)
    weeks, week = [], []
    for d in _days(start, end):
        s = staffing_on(conn, unit_id, d)
        week.append({**s, "day": d.day, "in_month": d.month == first.month, "today": d == date.today(),
                     "weekend": d.weekday() >= 5, "holiday": hol.get(d, ""),
                     "short": s["on_duty"] < s["min_on_duty"], "tight": s["on_duty"] == s["min_on_duty"]})
        if len(week) == 7:
            weeks.append(week)
            week = []
    conn.close()
    prev = (first - timedelta(days=1)).replace(day=1)
    nxt = last + timedelta(days=1)
    in_month = [c for w in weeks for c in w if c["in_month"]]
    return {"ym": first.strftime("%Y-%m"), "label": f"{first.year} 年 {first.month} 月",
            "prev": prev.strftime("%Y-%m"), "next": nxt.strftime("%Y-%m"), "weeks": weeks,
            "short_days": sum(c["short"] for c in in_month),
            "leave_days": sum(len(c["on_leave"]) for c in in_month),
            "holidays": sorted({(k, v) for k, v in hol.items() if k.month == first.month})}


# ---------- Excel 月報 ----------

def _overlap_days(s: str, e: str, first: date, last: date) -> int:
    a, b = max(date.fromisoformat(s), first), min(date.fromisoformat(e), last)
    return max(0, (b - a).days + 1)


def monthly_report(ym: str | None = None) -> tuple[str, bytes]:
    """產生月報 Excel：個人統計、休假明細、單位人力、換休紀錄。回傳（檔名, 內容）。"""
    from . import xlsx
    first = _month(ym)
    last = _month_end(first)
    conn = db.connect()
    hol = holiday_map(first, last, conn)
    reqs = conn.execute(
        "SELECT r.*, s.name, s.rank, s.role, u.name AS unit_name, d.name AS deputy_name,"
        " (SELECT actor FROM request_events e WHERE e.request_id=r.id AND e.action IN ('核准','駁回')"
        "  ORDER BY e.id DESC LIMIT 1) AS decided_by"
        " FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id JOIN units u ON u.id=s.unit_id"
        " LEFT JOIN soldiers d ON d.id=r.deputy_id"
        " WHERE r.status!='草稿' AND r.start_date<=? AND r.end_date>=? ORDER BY r.start_date, r.id",
        (last.isoformat(), first.isoformat())).fetchall()
    people = conn.execute("SELECT s.*, u.name AS unit_name FROM soldiers s JOIN units u ON u.id=s.unit_id"
                          " ORDER BY s.unit_id, s.id").fetchall()
    bal = {}
    for r in conn.execute("SELECT * FROM leave_balances WHERE leave_type IN ('榮譽假','慰勞假')"):
        bal[(r["soldier_id"], r["leave_type"])] = r["days_left"]

    # 1. 個人統計（只算已核准，天數只算落在這個月的部分）
    used = {}
    for r in reqs:
        if r["status"] == "已核准":
            k = (r["soldier_id"], r["leave_type"])
            used[k] = used.get(k, 0) + _overlap_days(r["start_date"], r["end_date"], first, last)
    s1 = [["單位", "姓名", "階級", "職務", *[f"{t}（本月天數）" for t in LEAVE_TYPES], "本月合計",
           "榮譽假剩餘", "慰勞假剩餘", "被要求調整次數"]]
    for p in people:
        row = [used.get((p["id"], t), 0) for t in LEAVE_TYPES]
        s1.append([p["unit_name"], p["name"], p["rank"], p["role"], *row, sum(row),
                   bal.get((p["id"], "榮譽假"), 0), bal.get((p["id"], "慰勞假"), 0), p["adjust_count"]])

    # 2. 休假明細
    s2 = [["申請編號", "單位", "姓名", "階級", "假別", "開始", "結束", "天數", "本月天數", "狀態",
           "代理人", "核准／駁回", "交接完成", "回報返營", "返營確認"]]
    for r in reqs:
        s2.append([r["id"], r["unit_name"], r["name"], r["rank"], r["leave_type"], r["start_date"], r["end_date"],
                   r["days"], _overlap_days(r["start_date"], r["end_date"], first, last), r["status"],
                   r["deputy_name"] or "", r["decided_by"] or "", "是" if r["handover_done"] else "",
                   (r["returned_at"] or "")[:16], r["return_checked_by"] or ""])

    # 3. 單位人力（每天）
    units_ = conn.execute("SELECT * FROM units ORDER BY id").fetchall()
    head = ["日期", "星期", "國定假日"]
    for u in units_:
        head += [f"{u['name']} 留守/總人數", f"{u['name']} 休假人員", f"{u['name']} 人力不足"]
    s3 = [head]
    for d in _days(first, last):
        row = [d.isoformat(), WEEKDAY_NAMES[d.weekday()], hol.get(d, "")]
        for u in units_:
            st = staffing_on(conn, u["id"], d)
            names = "、".join(f"{x['name']}{'' if x['status'] == '已核准' else '（' + x['status'] + '）'}"
                             for x in st["on_leave"])
            row += [f"{st['on_duty']}/{st['headcount']}", names,
                    f"低於最低 {st['min_on_duty']} 人" if st["on_duty"] < st["min_on_duty"] else ""]
        s3.append(row)

    # 4. 換休紀錄（這個月建立或處理的）
    s4 = [["換休單", "申請人", "原本日期", "對象", "對方原本日期", "狀態", "核准人", "說明", "建立時間", "最後更新"]]
    for w in conn.execute(
            "SELECT w.*, a.name AS a_name, b.name AS b_name FROM swaps w"
            " JOIN soldiers a ON a.id=w.requester_id JOIN soldiers b ON b.id=w.target_id"
            " WHERE substr(w.created_at,1,7)=? OR substr(w.updated_at,1,7)=? ORDER BY w.id",
            (first.strftime("%Y-%m"), first.strftime("%Y-%m"))):
        ra = conn.execute("SELECT start_date, end_date FROM leave_requests WHERE id=?", (w["requester_request_id"],)).fetchone()
        rb = conn.execute("SELECT start_date, end_date FROM leave_requests WHERE id=?", (w["target_request_id"],)).fetchone()
        # 已完成的換休，兩筆申請的日期已經互換過了
        a_txt, b_txt = (_range_text(rb["start_date"], rb["end_date"]), _range_text(ra["start_date"], ra["end_date"])) \
            if w["status"] == "已完成" else (_range_text(ra["start_date"], ra["end_date"]), _range_text(rb["start_date"], rb["end_date"]))
        s4.append([w["id"], w["a_name"], a_txt, w["b_name"], b_txt, w["status"], w["decided_by"] or "",
                   w["admin_note"] or "", w["created_at"][:16], w["updated_at"][:16]])
    conn.close()

    total = sum(r[-4] for r in s1[1:])
    s5 = [["項目", "內容"], ["月份", f"{first.year} 年 {first.month} 月"],
          ["產生時間", datetime.now().strftime("%Y-%m-%d %H:%M")], ["產生者", actor() or ""],
          ["本月已核准休假總天數", total], ["本月休假申請筆數（不含草稿）", len(reqs)],
          ["本月國定假日", "、".join(f"{k.isoformat()}（{v}）" for k, v in sorted(hol.items())) or "無"],
          ["說明", "「本月天數」只算落在本月的天數；個人統計只算已核准的休假。休假事由與證明文件不列入月報。"]]
    data = xlsx.build([("個人統計", s1), ("休假明細", s2), ("單位人力", s3), ("換休紀錄", s4), ("說明", s5)])
    return f"排休月報_{first.strftime('%Y-%m')}.xlsx", data


# ---------- 統計儀表板 ----------

def record_ai_check(kind: str, passed: bool, reason: str = "") -> None:
    """記錄 AI 有沒有通過程式檢查（只記結果，不記對話內容）。記錄失敗不影響主流程。"""
    try:
        conn = db.connect()
        conn.execute("INSERT INTO ai_checks (kind, passed, reason) VALUES (?,?,?)",
                     (kind, int(bool(passed)), (reason or "")[:200]))
        conn.close()
    except Exception:  # noqa: BLE001
        pass


def _pct(a: int, b: int):
    return round(a / b * 100) if b else None


def stats_dashboard(year: int | None = None) -> dict:
    year = year or date.today().year
    conn = db.connect()
    y0, y1 = f"{year}-01-01", f"{year}-12-31"

    # 1. 各單位休假使用率（榮譽假＋慰勞假：已核准天數 ÷（已核准天數＋剩餘天數））
    units_ = []
    for u in conn.execute("SELECT * FROM units ORDER BY id").fetchall():
        heads = conn.execute("SELECT COUNT(*) FROM soldiers WHERE unit_id=?", (u["id"],)).fetchone()[0]
        by_type = {r["leave_type"]: r["d"] for r in conn.execute(
            "SELECT r.leave_type, SUM(r.days) AS d FROM leave_requests r JOIN soldiers s ON s.id=r.soldier_id"
            " WHERE s.unit_id=? AND r.status='已核准' AND r.start_date BETWEEN ? AND ? GROUP BY r.leave_type",
            (u["id"], y0, y1))}
        left = conn.execute(
            "SELECT COALESCE(SUM(b.days_left),0) FROM leave_balances b JOIN soldiers s ON s.id=b.soldier_id"
            " WHERE s.unit_id=? AND b.leave_type IN ('榮譽假','慰勞假')", (u["id"],)).fetchone()[0]
        reward = by_type.get("榮譽假", 0) + by_type.get("慰勞假", 0)
        total = sum(by_type.values())
        units_.append({"name": u["name"], "heads": heads, "reward_used": reward, "reward_left": left,
                       "rate": _pct(reward, reward + left), "total_days": total,
                       "per_person": round(total / heads, 1) if heads else 0,
                       "by_type": [(t, by_type.get(t, 0)) for t in LEAVE_TYPES if by_type.get(t)]})

    # 2. AI 正確率（最近 30 天）
    since = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    checks = {}
    for r in conn.execute("SELECT kind, COUNT(*) AS n, SUM(passed) AS ok FROM ai_checks WHERE created_at>=?"
                          " GROUP BY kind", (since,)):
        checks[r["kind"]] = {"n": r["n"], "ok": r["ok"] or 0, "rate": _pct(r["ok"] or 0, r["n"])}
    top_reasons = conn.execute(
        "SELECT reason, COUNT(*) AS n FROM ai_checks WHERE passed=0 AND created_at>=? AND reason!=''"
        " GROUP BY reason ORDER BY n DESC LIMIT 5", (since,)).fetchall()
    inq_total = conn.execute("SELECT COUNT(*) FROM inquiries WHERE created_at>=?", (since,)).fetchone()[0]
    inq_wrong = conn.execute("SELECT COUNT(*) FROM inquiries WHERE created_at>=? AND answered_by LIKE '系統（誤%'",
                             (since,)).fetchone()[0]
    pro = {k: n for k, n in conn.execute(
        "SELECT status, COUNT(*) FROM proactive_alerts WHERE sent_by IS NOT 'ai' AND status IN ('已發送','已略過')"
        " GROUP BY status")}

    # 3. 平均審核時間：每月、每個單位
    rows = conn.execute(
        "SELECT e1.created_at AS s, MIN(e2.created_at) AS d, u.name AS unit FROM request_events e1"
        " JOIN request_events e2 ON e2.request_id=e1.request_id AND e2.action IN ('核准','駁回','退回補件','請他改期')"
        "  AND e2.id > e1.id"
        " JOIN leave_requests r ON r.id=e1.request_id JOIN soldiers s ON s.id=r.soldier_id JOIN units u ON u.id=s.unit_id"
        " WHERE e1.action='送出' GROUP BY e1.id").fetchall()
    by_month, by_unit = {}, {}
    for r in rows:
        try:
            h = (datetime.fromisoformat(r["d"]) - datetime.fromisoformat(r["s"])).total_seconds() / 3600
        except (TypeError, ValueError):
            continue
        by_month.setdefault(r["d"][:7], []).append(h)
        by_unit.setdefault(r["unit"], []).append(h)
    months = []
    m = date.today().replace(day=1)
    for _ in range(6):
        hs = by_month.get(m.strftime("%Y-%m"), [])
        months.append({"month": f"{m.month} 月", "hours": round(statistics.mean(hs), 1) if hs else None, "n": len(hs)})
        m = (m - timedelta(days=1)).replace(day=1)
    months.reverse()
    pending_now = conn.execute("SELECT MIN(r.updated_at) FROM leave_requests r WHERE r.status IN ('待審核','審核中')").fetchone()[0]
    conn.close()
    all_h = [h for hs in by_unit.values() for h in hs]
    return {
        "year": year, "units": units_,
        "max_rate": max([u["rate"] or 0 for u in units_] + [1]),
        "checks": checks, "top_reasons": top_reasons,
        "inq_total": inq_total, "inq_wrong": inq_wrong,
        "pro_sent": pro.get("已發送", 0), "pro_skipped": pro.get("已略過", 0),
        "pro_rate": _pct(pro.get("已發送", 0), pro.get("已發送", 0) + pro.get("已略過", 0)),
        "review_avg": round(statistics.mean(all_h), 1) if all_h else None,
        "review_median": round(statistics.median(all_h), 1) if all_h else None,
        "review_n": len(all_h), "months": months,
        "max_hours": max([x["hours"] or 0 for x in months] + [1]),
        "unit_hours": [{"unit": k, "hours": round(statistics.mean(v), 1), "n": len(v)} for k, v in by_unit.items()],
        "oldest_pending": pending_now,
    }


# ---------- 通知 ----------

def notify(soldier_id: int, message: str) -> None:
    conn = db.connect()
    conn.execute("INSERT INTO notifications (soldier_id, message) VALUES (?, ?)", (soldier_id, message))
    row = conn.execute("SELECT line_user_id FROM soldiers WHERE id = ?", (soldier_id,)).fetchone()
    conn.close()
    if row and row["line_user_id"] and not row["line_user_id"].startswith("dev-"):
        line_api.push(row["line_user_id"], message)
