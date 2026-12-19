"""網頁伺服器：LINE Webhook、休假申請表單、行政人員後台、LINE 模擬器、提醒排程。"""
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import BackgroundTasks, Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import agent, config, copilot, dateparse, db, line_api, services
from .config import DEV_MODE, LINE_ENABLED, SECRET_KEY, UPLOAD_DIR

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("app")

db.init_db()


PROACTIVE_HOUR = 8  # 每天早上 8 點後做一次 AI 主動掃描


def _reminder_loop(stop: threading.Event) -> None:
    """每 10 分鐘檢查一次：休假前交接提醒、明天開始休假提醒、今天收假返營提醒。
    每天一次：AI 主動掃描。「很久沒休假」由 AI 直接發送；「人力不足」產生「待確認」的提醒給行政人員。"""
    last_scan = None
    while not stop.is_set():
        try:
            d = services.check_downtime()  # 先檢查：剛從睡眠／關機恢復就通知行政人員
            if d:
                log.warning("系統曾經停擺 %d 分鐘，已通知行政人員", d["minutes"])
        except Exception:
            log.exception("停擺檢查失敗")
        try:
            n = services.run_reminders()
            if n:
                log.info("已發送 %d 則提醒", n)
            c = services.run_handover_deadline()
            if c:
                log.info("未完成交接，自動取消 %d 筆休假", c)
            services.run_return_check()
            services.run_daily_digest()
        except Exception:
            log.exception("提醒排程失敗")
        try:
            b = services.backup_db()  # 每天第一次執行時備份
            if b["made"]:
                log.info("資料庫已備份到 %s", b["file"])
        except Exception:
            log.exception("資料庫備份失敗")
        now = datetime.now()
        if last_scan != now.date() and now.hour >= PROACTIVE_HOUR:
            last_scan = now.date()
            try:
                copilot.proactive_scan()
            except Exception:
                log.exception("AI 主動掃描失敗")
        stop.wait(600)


@asynccontextmanager
async def lifespan(_app):
    stop = threading.Event()
    threading.Thread(target=_reminder_loop, args=(stop,), daemon=True).start()
    yield
    stop.set()


app = FastAPI(title="排休小助理", lifespan=lifespan)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

WELCOME = (
    "你好！我是排休小助理 👋\n"
    "第一次使用請輸入「新增人員」，我會給你一個表單連結，填好姓名、階級、職務、單位和假期天數，按「新增人員」就加入了。\n"
    "（如果行政人員給你綁定碼，也可以輸入「綁定 123456」）"
)
FEATURES = (
    "🧰 排休小助理可以幫你做這些事（直接用平常說話的方式打字就可以）：\n"
    "\n"
    "📅 請假\n"
    "・申請休假：例如「我要請榮譽假 12/25 到 12/26」\n"
    "・幫你找人力足夠的日期：例如「下個月想休 3 天」「想在連假休兩天」\n"
    "・查假期還剩幾天、查申請進度、取消申請\n"
    "\n"
    "🔁 換休\n"
    "・說「我要換休」，系統自動幫你找同單位、同職務、同階級類別的人互換\n"
    "・對方同意後送主管核准\n"
    "\n"
    "🔔 提醒與回報\n"
    "・休假前一天提醒你、告訴你代理人是誰，回覆「交接完成」\n"
    "・收假前一天提醒返營時間，回營後回覆「已返營」\n"
    "\n"
    "❓ 問問題\n"
    "・問規定：例如「婚假要附什麼文件？」，或「所有請假規則」看總覽\n"
    "・規定沒寫到的，說「幫我問行政人員」，行政人員回覆後會通知你\n"
    "・對自己的假期天數有疑問，說「假期疑問」\n"
    "・看單位公告：「公告」\n"
    "\n"
    "輸入「選單」可以看固定指令。"
)
# 「你有什麼功能」「有哪些功能」「這個系統可以做什麼」「你會做什麼」
FEATURE_WORDS = re.compile(r"(什麼|哪些)功能|功能(有哪些|介紹|說明)|^功能[?？。!！]*$"
                           r"|(你|系統|小助理|這個)?(可以|能|會)(做|幫我做|幫忙)?(什麼|哪些)(事)?[?？。!！]*$"
                           r"|^(這個|這|你|系統|小助理)?(要|該)?(怎麼|如何)(使)?用[?？。!！]*$|使用說明|使用方法")
# 「有什麼假可以請」「可以請哪些假」「假別有哪些」「有幾種假」
# 只問其中一項：「哪些假期需要上傳檔案」「哪些假要提前申請」「什麼假要寫事由」
LEAVE_TOPICS = (("docs", re.compile(r"上傳|檔案|文件|證明|附件")),
                ("notice", re.compile(r"提前|幾天前|事前|多久前")),
                ("reason", re.compile(r"事由|理由|原因")))
LEAVE_TYPE_WORDS = re.compile(r"(什麼|哪些|哪幾種|幾種)假|的假(有哪些|有什麼|是哪些|有幾種)|假別(有哪些|有什麼|種類)|假的種類")
REGISTER_WORDS = ("新增人員", "註冊", "加入", "我要加入")
CODE_ONLY = re.compile(r"^綁定\s*(\d{6})$")
ADMIN_BIND = re.compile(r"^行政綁定\s*(\d{6})$")
ADMIN_RESTORE = re.compile(r"^(恢復休假|維持取消)\s*#?(\d+)$")
ADMIN_RETURN = re.compile(r"^確認返營\s*#?(\d+)\s*(.*)$")


def _admin_command(line_user_id: str, text: str) -> str | None:
    """行政人員在 LINE 按按鈕（或打字）處理待辦。不是行政人員指令就回傳 None。"""
    m = ADMIN_BIND.match(text)
    if m:
        try:
            return services.admin_bind_line(line_user_id, m.group(1))
        except services.ServiceError as e:
            return str(e)
    adm = services.admin_by_line(line_user_id)
    if not adm:
        return None
    token = services.ACTOR.set(adm["name"])  # 紀錄上寫是哪位行政人員按的
    token2 = services.ACTOR_SOLDIER.set(adm["soldier_id"])  # 自己的假不能自己決定
    try:
        if text == "待辦":
            return services.admin_todo_text() or "目前沒有待辦事項 👍"
        m = ADMIN_RESTORE.match(text)
        if m:
            return services.decide_restore(int(m.group(2)), m.group(1) == "恢復休假")
        m = ADMIN_RETURN.match(text)
        if m:
            return services.check_return(int(m.group(1)), m.group(2) or "LINE 確認已到營")
    except services.ServiceError as e:
        return str(e)
    finally:
        services.ACTOR.reset(token)
        services.ACTOR_SOLDIER.reset(token2)
    return None


ADMIN_WELCOME = ("這是排休小助理的「行政人員專用」帳號。\n"
                 "請到後台「行政人員與備份」按「產生 LINE 綁定碼」，再傳「行政綁定 123456」給我。\n"
                 "（請假、查假期請用一般的排休小助理帳號）")


def handle_admin_text(line_user_id: str, text: str) -> str:
    """行政人員專用 LINE 帳號收到的訊息：只處理行政指令。"""
    text = text.strip()
    reply = _admin_command(line_user_id, text)
    if reply:
        return reply
    if not services.admin_by_line(line_user_id):
        return ADMIN_WELCOME
    return ("我可以幫你：\n・待辦：查看目前的待辦\n・恢復休假 編號／維持取消 編號\n・確認返營 編號 狀況\n"
            "需要你決定的事會直接推播過來，按訊息下方的按鈕就可以。\n（請假、查假期請用一般的排休小助理帳號）")


# 對自己的假期天數有疑問：「假期疑問」「我對我的假期有疑問」「我的榮譽假天數好像算錯了」「慰勞假怎麼變少了」
QUOTA_WORDS = re.compile(r"(假期|假|天數|餘額|榮譽假|慰勞假)[^，,。？?!！]{0,6}(疑問|有問題|不對|不正確|算錯|錯了|怪怪|少了|變少|不見|怎麼少|少[一二兩三四五\d]天)")
QUOTA_NOT = re.compile(r"規定|怎麼請|如何請|可以請|申請|轉給|問行政")  # 問規定、要申請的，不是對天數有疑問
# 想看全部規定：「可以給我所有請假規則嗎」「請假規定有哪些」「休假規定整理一下」
ALL_RULES = re.compile(r"(所有|全部|完整|整理|列出|總覽|一覽).{0,8}(規則|規定)|(規則|規定).{0,4}(有哪些|全部|整理|總覽|一覽|列出)"
                       r"|^(請假|休假)?(規則|規定)[?？。!！]*$")
RETURN_WORDS = re.compile(r"^(我)?(已經?)?(返營|回營|收假回來)(了)?[!！。.～~ ]*$")
BOUND_OK = "{} 你好，已經加入排休小助理！可以直接問我：\n・我還剩幾天假？\n・我想申請下週五的榮譽假\n・病假要附什麼文件？"


def _bind_flow(line_user_id: str, text: str, soldier) -> str | None:
    """加入：輸入「新增人員」拿表單連結自己填，或用行政人員給的綁定碼。不是這類訊息就回傳 None。"""
    if text in REGISTER_WORDS:
        if soldier:
            return f"你已經加入了（{soldier['unit_name']} {soldier['rank']} {soldier['name']}），不用再新增。"
        try:
            url = services.create_register_link(line_user_id)
        except services.ServiceError as e:
            return str(e)
        return (f"請打開這個連結，填好姓名、階級、職務、單位和假期天數，按「新增人員」就完成了：\n{url}\n"
                f"（連結 {services.REGISTER_MINUTES} 分鐘內有效，只能你自己使用，請不要轉傳給別人）")
    c = CODE_ONLY.match(text)
    if c:
        try:
            name = services.bind(line_user_id, c.group(1))
        except services.ServiceError as e:
            return str(e)
        return BOUND_OK.format(name)
    if text.startswith("綁定"):
        return "綁定碼是 6 位數字，例如：綁定 123456"
    return None


# ---------- 共用：處理一則文字訊息（LINE 與模擬器都走這裡） ----------

MENU_PICK = re.compile(r"^#?(\d{1,2})[.。、]?$")


def _menu_pick(soldier, n: int) -> str:
    """看完「選單」後只回編號：對應到選單上的功能。要補資料的，告訴他怎麼輸入。"""
    sid = soldier["id"]
    simple = {1: "查假期", 2: "查進度", 8: "換休", 10: "交接完成", 11: "公告"}
    if n in simple:
        return agent.keyword_reply(soldier, simple[n])[0]
    if n == 3:
        return ("要請哪一種假、哪幾天？可以直接說，例如：\n・我要請榮譽假 1/5 到 1/6\n"
                "・申請 榮譽假 2026-12-25 2026-12-26\n不確定哪天好，可以先輸入「建議 3 天」。")
    if n == 4:
        return "想休幾天？例如輸入「建議 3 天」，或說「下個月想休三天，什麼時候比較好？」"
    if n == 5:
        return services.rules_overview() + "\n\n想查某一項，輸入「規定 婚假」或直接問「病假要附什麼文件？」"
    if n == 6:
        return "請輸入「問行政 你的問題」，例如「問行政 休假可以帶筆電嗎」。行政人員回覆後會用LINE通知你。"
    if n == 7:
        return agent.keyword_reply(soldier, "查進度")[0] + "\n\n要取消哪一筆？請輸入「取消 編號」，例如「取消 5」。"
    if n == 9:
        return "請輸入「同意換休 編號」或「拒絕換休 編號」，編號在別人傳來的換休通知裡。"
    if n == 12:
        try:
            return services.report_return(sid)
        except services.ServiceError as e:
            return str(e)
    if n == 13:
        return ("請在這個頁面寫下你的疑問，會先送給行政人員（30 分鐘內有效）：\n"
                f"{services.create_quota_link(sid)}")
    return "請回覆 1 到 13 的編號，或輸入「選單」再看一次。"


def handle_text(line_user_id: str, text: str) -> str:
    text = dateparse.normalize(text).strip()  # 全形數字和符號（１２／１７）先換成半形
    if config.ADMIN_LINE_ENABLED:  # 已經有行政人員專用帳號：行政的事只在那邊處理
        if ADMIN_BIND.match(text):
            return "行政綁定請傳給「行政人員專用」的 LINE 帳號（後台「行政人員與備份」頁有 QR Code）。"
    else:  # 還沒設定行政人員專用帳號：暫時在這個帳號處理
        reply = _admin_command(line_user_id, text)
        if reply:
            return reply
    soldier = services.soldier_by_line(line_user_id)
    if not soldier or text.startswith("綁定") or text in REGISTER_WORDS:
        reply = _bind_flow(line_user_id, text, soldier)
        if reply:
            return reply
    if not soldier:
        return WELCOME
    sess = agent._session(soldier["id"])
    if text in ("選單", "menu", "說明", "help"):
        sess.pop("swap_pick", None); sess.pop("swap_mine", None)  # 接下來回的編號是選單的編號
        return agent.MENU
    # 只回一個數字：就是選單的編號（除非上一則正在請他選換休日期、或在問他要休幾天）
    if (m := MENU_PICK.match(text)) and not (sess.get("swap_pick") or sess.get("swap_mine") or sess["pending"]) \
            and not (sess["turns"] and "幾天" in sess["turns"][-1][1][-40:]):
        return _menu_pick(soldier, int(m.group(1)))
    if QUOTA_WORDS.search(text) and not QUOTA_NOT.search(text):  # 對假期天數有疑問：給只屬於本人的頁面連結
        return ("請在這個頁面寫下你的疑問，會先送給行政人員（30 分鐘內有效）：\n"
                f"{services.create_quota_link(soldier['id'])}\n"
                "如果行政人員駁回、你還是覺得有問題，也是在這個頁面按「轉給主管」。")
    if FEATURE_WORDS.search(text):
        return FEATURES
    if LEAVE_TYPE_WORDS.search(text) and not re.search(r"\d|明天|後天|下週|下個月|休\s*\d", text) \
            and not re.search(r"生病|看病|結婚|過世|往生|去世|生產|老婆|太太|小孩|寶寶|出國", text):  # 說了狀況的，交給 AI 查那一種假
        topic = next((k for k, rx in LEAVE_TOPICS if rx.search(text)), None)
        if topic:  # 問的是「哪些假要…」：只回答那一項
            return services.leave_types_by(topic)
        if "規定" not in text:
            return services.leave_types_text(soldier["id"])
    if ALL_RULES.search(text):  # 想看全部規定：程式整理的總覽 + 完整規定網頁
        return services.rules_overview()
    if RETURN_WORDS.match(text):  # 收假回報：固定說法直接記錄，不用經過 AI
        try:
            return services.report_return(soldier["id"])
        except services.ServiceError as e:
            return str(e)
    if text in ("重新開始", "reset"):
        agent.reset_session(soldier["id"])
        return "好的，我們重新開始。有什麼需要幫忙的嗎？"
    return agent.chat(soldier, text)


# ---------- LINE Webhook ----------

def _process_line_event(event: dict) -> None:
    user_id = event.get("source", {}).get("userId")
    if not user_id:
        return
    if event.get("type") == "follow":  # 加入好友：1. 歡迎與加入方式 2. 所有請假規定 3. 系統功能
        line_api.reply(event["replyToken"], [WELCOME, services.rules_overview(), FEATURES])
        return
    if event.get("type") != "message":
        return
    msg = event.get("message", {})
    if msg.get("type") != "text":
        line_api.reply(event["replyToken"], "目前只看得懂文字訊息喔！")
        return
    line_api.show_loading(user_id)
    try:
        answer = handle_text(user_id, msg.get("text", ""))
    except Exception:
        log.exception("處理訊息失敗")
        answer = "系統發生錯誤，請稍後再試。"
    # reply token 有時效，AI 想太久會失效，失敗就改用推播
    if not line_api.reply(event["replyToken"], answer):
        line_api.push(user_id, answer)


@app.post("/callback")
async def line_callback(request: Request, background: BackgroundTasks):
    if not LINE_ENABLED:
        raise HTTPException(503, "LINE 尚未設定")
    body = await request.body()
    if not line_api.verify_signature(body, request.headers.get("X-Line-Signature", "")):
        raise HTTPException(400, "簽章錯誤")
    for event in json.loads(body).get("events", []):
        background.add_task(_process_line_event, event)
    return "OK"


def _process_admin_event(event: dict) -> None:
    user_id = event.get("source", {}).get("userId")
    if not user_id:
        return
    if event.get("type") == "follow":
        line_api.reply(event["replyToken"], ADMIN_WELCOME, admin=True)
        return
    if event.get("type") != "message":
        return
    msg = event.get("message", {})
    if msg.get("type") != "text":
        line_api.reply(event["replyToken"], "目前只看得懂文字訊息喔！", admin=True)
        return
    try:
        answer = handle_admin_text(user_id, msg.get("text", ""))
    except Exception:
        log.exception("處理行政訊息失敗")
        answer = "系統發生錯誤，請稍後再試。"
    if not line_api.reply(event["replyToken"], answer, admin=True):
        line_api.push(user_id, answer, admin=True)


@app.post("/callback/admin")
async def line_admin_callback(request: Request, background: BackgroundTasks):
    """行政人員專用 LINE 帳號的 Webhook。"""
    if not config.ADMIN_LINE_ENABLED:
        raise HTTPException(503, "行政人員 LINE 帳號尚未設定")
    body = await request.body()
    if not line_api.verify_signature(body, request.headers.get("X-Line-Signature", ""), admin=True):
        raise HTTPException(400, "簽章錯誤")
    for event in json.loads(body).get("events", []):
        background.add_task(_process_admin_event, event)
    return "OK"


# ---------- 新增人員表單（官兵在 LINE 輸入「新增人員」拿到連結，自己填完就加入） ----------

def _register_ctx(token, error=None, form=None):
    return {"token": token, "units": services.units(), "error": error, "f": form or {}}


@app.get("/register/{token}", response_class=HTMLResponse)
def register_form(request: Request, token: str):
    if not services.register_link(token):
        return templates.TemplateResponse(request, "register_done.html", {"error": "這個連結已經用過或過期了，請回到 LINE 重新輸入「新增人員」。"})
    return templates.TemplateResponse(request, "register.html", _register_ctx(token))


@app.post("/register/{token}", response_class=HTMLResponse)
def register_submit(request: Request, token: str, name: str = Form(""), rank: str = Form(""), role: str = Form(""),
                    unit_id: int = Form(0), unit_name: str = Form("")):
    if unit_id:
        unit_name = ""  # 從清單選了就不用自己填的名稱
    form = {"name": name, "rank": rank, "role": role, "unit_id": unit_id, "unit_name": unit_name}
    try:
        p = services.self_register(token, name, rank, role, unit_id, unit_name)
    except services.ServiceError as e:
        if not services.register_link(token):
            return templates.TemplateResponse(request, "register_done.html", {"error": str(e)})
        return templates.TemplateResponse(request, "register.html", _register_ctx(token, str(e), form))
    services.notify(p["id"], BOUND_OK.format(p["name"]) + "\n（你的榮譽假、慰勞假天數會由行政人員設定，設定好會通知你）")
    return templates.TemplateResponse(request, "register_done.html", {"name": p["name"]})


# ---------- 假期天數疑問（官兵自己的頁面） ----------

def _quota_page(request: Request, token: str, msg: str = "", error: str = ""):
    s = services.quota_link_soldier(token)
    if not s:
        return templates.TemplateResponse(request, "register_done.html",
                                          {"error": "這個連結已經過期了，請回到 LINE 重新輸入「假期疑問」。"})
    disputes = services.my_disputes(s["id"])
    return templates.TemplateResponse(request, "quota_page.html", {
        "token": token, "s": s, "q": services.quota_map().get(s["id"], {}), "msg": msg, "error": error,
        "balances": services.balances(s["id"]), "changes": services.quota_changes(s["id"], 20), "disputes": disputes,
        "can_ask": not any(d["status"] in ("待行政人員處理", "待主管處理", "行政人員駁回") for d in disputes)})


@app.get("/quota/{token}", response_class=HTMLResponse)
def quota_page(request: Request, token: str):
    return _quota_page(request, token)


@app.post("/quota/{token}", response_class=HTMLResponse)
def quota_submit(request: Request, token: str, action: str = Form("ask"), text: str = Form(""), did: int = Form(0)):
    s = services.quota_link_soldier(token)
    if not s:
        return _quota_page(request, token)
    try:
        msg = services.escalate_dispute(s["id"], did, text) if action == "escalate" else services.create_dispute(s["id"], text)
    except services.ServiceError as e:
        return _quota_page(request, token, error=str(e))
    return _quota_page(request, token, msg=msg)


@app.get("/admin/quota", response_class=HTMLResponse)
def admin_quota(request: Request, msg: str = "", error: str = ""):
    _need_admin(request)
    return templates.TemplateResponse(request, "admin_quota.html", {
        "disputes": services.disputes_for_admin(), "changes": services.quota_changes(), "quota": services.quota_map(),
        "msg": msg, "error": error})


@app.post("/admin/quota/{did}")
def admin_quota_handle(request: Request, did: int, action: str = Form(""), reply: str = Form(""),
                       honor: int = Form(0), comfort: int = Form(0)):
    _need_admin(request)
    try:
        return RedirectResponse(f"/admin/quota?msg={quote(services.handle_dispute(did, action, reply, honor, comfort))}",
                                status_code=303)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/quota?error={quote(str(e))}", status_code=303)


# ---------- 休假申請表單（事由與證明文件只在這裡填，不經過 LINE） ----------

ALLOWED_EXT = {".pdf", ".jpg", ".jpeg", ".png"}
MAX_UPLOAD = 5 * 1024 * 1024


def _apply_ctx(r, error):
    return {"r": r, "error": error,
            "need_reason": services.REASON_REQUIRED.get(r["leave_type"]),
            "need_doc": services.DOCS_REQUIRED.get(r["leave_type"])}


@app.get("/apply/{token}", response_class=HTMLResponse)
def apply_form(request: Request, token: str):
    r = services.request_by_token(token)
    if not r:
        raise HTTPException(404, "找不到這筆申請")
    return templates.TemplateResponse(request, "apply.html", _apply_ctx(r, None))


@app.post("/apply/{token}", response_class=HTMLResponse)
async def apply_submit(request: Request, token: str, reason: str = Form(""),
                       attachment: UploadFile | None = File(None)):
    r = services.request_by_token(token)
    if not r:
        raise HTTPException(404, "找不到這筆申請")
    saved = None
    try:
        if attachment and attachment.filename:
            ext = Path(attachment.filename).suffix.lower()
            if ext not in ALLOWED_EXT:
                raise services.ServiceError("只接受 PDF、JPG、PNG 檔案。")
            data = await attachment.read()
            if len(data) > MAX_UPLOAD:
                raise services.ServiceError("檔案不能超過 5MB。")
            saved = f"{r['id']}_{secrets.token_hex(8)}{ext}"
            (UPLOAD_DIR / saved).write_bytes(data)
        services.submit_form(token, reason, saved)
    except services.ServiceError as e:
        return templates.TemplateResponse(request, "apply.html", _apply_ctx(r, str(e)))
    return templates.TemplateResponse(request, "apply_done.html", {"r": services.request_by_token(token)})


# ---------- 行政人員後台 ----------

def _sign(value: str) -> str:
    return hmac.new(SECRET_KEY.encode(), value.encode(), hashlib.sha256).hexdigest()


def _cookie_for(a) -> str:
    # 簽章包含密碼雜湊：改密碼或停用帳號後，舊的登入就失效
    aid = str(a["id"])
    return aid + "." + _sign(aid + ":" + a["pw_hash"])


def _current_admin(request: Request):
    raw = request.cookies.get("admin", "")
    aid, _, sig = raw.partition(".")
    if not aid.isdigit():
        return None
    a = services.admin_by_id(int(aid))
    if not a or not hmac.compare_digest(raw, _cookie_for(a)):
        return None
    return a


def _need_admin(request: Request):
    a = _current_admin(request)
    if not a:
        raise HTTPException(303, headers={"Location": "/admin/login"})
    services.ACTOR.set(a["name"])        # 之後的動作都記在這位行政人員名下
    services.ACTOR_SOLDIER.set(a["soldier_id"])  # 自己的假不能自己核准
    services.ACTOR_ROLE.set(a["role"])            # 主管才能管理行政人員帳號
    request.state.admin_role = a["role"]
    request.state.admin_soldier_id = a["soldier_id"]  # 自己的事不顯示處理按鈕
    request.state.admin_name = a["name"]
    request.state.admin_id = a["id"]
    return a


LOGIN_FAILS: dict[str, list[float]] = {}   # 同一個來源 15 分鐘內猜錯 10 次就先擋住


def _login_blocked(ip: str) -> bool:
    now = datetime.now().timestamp()
    LOGIN_FAILS[ip] = [t for t in LOGIN_FAILS.get(ip, []) if now - t < 900]
    return len(LOGIN_FAILS[ip]) >= 10


@app.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request):
    """完整休假規定（給官兵從 LINE 點開看；內容是 data/rules.md，行政人員改了重新啟動就更新）。"""
    import html
    out = []
    for line in config.RULES_PATH.read_text(encoding="utf-8").splitlines():
        t = html.escape(line.strip())
        t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
        if not t:
            continue
        if t.startswith("# "):
            out.append(f"<h1>{t[2:]}</h1>")
        elif t.startswith("## "):
            out.append(f'<h2 id="{t[3:]}">{t[3:]}</h2>')
        elif t.startswith("&gt; "):
            out.append(f'<p class="notice">{t[5:]}</p>')
        elif re.match(r"^\d+\. ", t):
            out.append(f'<p style="margin:2px 0 2px 1em">{t}</p>')
        else:
            out.append(f"<p>{t}</p>")
    return templates.TemplateResponse(request, "rules.html", {"body": "\n".join(out)})


@app.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(request: Request):
    return templates.TemplateResponse(request, "admin_login.html", {"error": None, "name": ""})


@app.post("/admin/login")
def admin_login(request: Request, name: str = Form(""), password: str = Form("")):
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()
    if _login_blocked(ip):
        return templates.TemplateResponse(request, "admin_login.html",
                                          {"error": "錯誤次數太多，請 15 分鐘後再試。", "name": name})
    a = services.admin_login(name, password)
    if not a:
        LOGIN_FAILS.setdefault(ip, []).append(datetime.now().timestamp())
        return templates.TemplateResponse(request, "admin_login.html", {"error": "名稱或密碼錯誤", "name": name})
    LOGIN_FAILS.pop(ip, None)
    resp = RedirectResponse("/admin", status_code=303)
    resp.set_cookie("admin", _cookie_for(a), httponly=True, samesite="lax")
    return resp


def _qr_svg(url: str) -> str:
    import segno
    return segno.make(url, error="m").svg_inline(scale=5, border=2)


def _line_qr(code: str | None = None) -> dict:
    """加好友的 QR Code；有綁定碼時再加一個「掃了就打開聊天室、綁定碼已經填好」的 QR Code。"""
    bot = line_api.bot_basic_id(admin=True)  # 只顯示行政人員專用帳號
    if not bot:
        return {}
    out = {"bot_id": bot, "friend_url": f"https://line.me/R/ti/p/{bot}"}
    out["friend_qr"] = _qr_svg(out["friend_url"])
    if code:
        out["bind_url"] = f"https://line.me/R/oaMessage/{bot}/?{quote('行政綁定 ' + code)}"
        out["bind_qr"] = _qr_svg(out["bind_url"])
    return out


@app.get("/admin/admins", response_class=HTMLResponse)
def admin_accounts(request: Request, msg: str | None = None, error: str | None = None):
    me = _need_admin(request)
    return templates.TemplateResponse(request, "admin_accounts.html", {
        "admins": services.admins(), "me": me, "msg": msg, "error": error, "backup": services.backup_status(),
        "line": _line_qr(), "soldiers": services.soldier_options(), "base_url": config.BASE_URL})


def _accounts_redirect(fn, *args):
    try:
        return RedirectResponse(f"/admin/admins?msg={quote(fn(*args))}", status_code=303)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/admins?error={quote(str(e))}", status_code=303)


@app.post("/admin/admins/add")
def admin_add_account(request: Request, name: str = Form(""), password: str = Form(""), password2: str = Form(""),
                      soldier_id: int = Form(0), role: str = Form("行政人員")):
    _need_admin(request)
    return _accounts_redirect(services.add_admin, name, password, password2, soldier_id or None, role)


@app.post("/admin/admins/{aid}/role")
def admin_account_role(request: Request, aid: int, role: str = Form(...)):
    me = _need_admin(request)
    return _accounts_redirect(services.set_admin_role, aid, role, me["id"])


@app.post("/admin/admins/{aid}/soldier")
def admin_account_soldier(request: Request, aid: int, soldier_id: int = Form(0)):
    _need_admin(request)
    return _accounts_redirect(services.set_admin_soldier, aid, soldier_id or None)


@app.post("/admin/admins/{aid}/active")
def admin_account_active(request: Request, aid: int, active: int = Form(...)):
    me = _need_admin(request)
    return _accounts_redirect(services.set_admin_active, aid, bool(active), me["id"])


@app.post("/admin/admins/password")
def admin_change_password(request: Request, old: str = Form(""), password: str = Form(""), password2: str = Form("")):
    me = _need_admin(request)
    try:
        services.change_admin_password(me["id"], old, password, password2)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/admins?error={quote(str(e))}", status_code=303)
    resp = RedirectResponse("/admin/login", status_code=303)
    resp.delete_cookie("admin")
    return resp


@app.post("/admin/admins/line/code", response_class=HTMLResponse)
def admin_line_code(request: Request):
    me = _need_admin(request)
    code = services.admin_bind_code(me["id"])  # 直接顯示在頁面上，不放在網址裡
    return templates.TemplateResponse(request, "admin_accounts.html", {
        "admins": services.admins(), "me": services.admin_by_id(me["id"]), "msg": None, "error": None,
        "backup": services.backup_status(), "bind_code": code, "bind_minutes": services.ADMIN_BIND_MINUTES,
        "line": _line_qr(code), "soldiers": services.soldier_options(), "base_url": config.BASE_URL})


@app.post("/admin/admins/line/unbind")
def admin_line_unbind(request: Request):
    me = _need_admin(request)
    services.admin_unbind_line(me["id"])
    return RedirectResponse(f"/admin/admins?msg={quote('已解除 LINE 綁定，之後不會再收到推播。')}", status_code=303)


@app.post("/admin/request/{rid}/restore")
def admin_restore(request: Request, rid: int, action: str = Form(...)):
    _need_admin(request)
    try:
        msg = services.decide_restore(rid, action == "restore")
    except services.ServiceError as e:
        msg = str(e)
    return RedirectResponse(f"/admin?msg={quote(msg)}", status_code=303)


@app.post("/admin/backup")
def admin_backup_now(request: Request):
    _need_admin(request)
    b = services.backup_db(force=True)
    return RedirectResponse(f"/admin/admins?msg={quote('已備份到 ' + b['file'])}", status_code=303)


@app.post("/admin/request/{rid}/return")
def admin_check_return(request: Request, rid: int, note: str = Form("")):
    _need_admin(request)
    try:
        msg = services.check_return(rid, note)
    except services.ServiceError as e:
        msg = str(e)
    return RedirectResponse(f"/admin?msg={quote(msg)}", status_code=303)


@app.get("/admin/logout")
def admin_logout():
    resp = RedirectResponse("/admin/login", status_code=303)
    resp.delete_cookie("admin")
    return resp


@app.get("/admin", response_class=HTMLResponse)
def admin_home(request: Request, status: str | None = None, msg: str | None = None):
    _need_admin(request)
    return templates.TemplateResponse(request, "admin_list.html", {
        "rows": services.admin_list(status), "status": status, "dash": services.dashboard(), "msg": msg,
        "statuses": ["待審核", "審核中", "退回補件", "已核准", "已駁回", "已取消"],
        "today": date.today().isoformat(),
    })


@app.post("/admin/reminders/run")
def admin_run_reminders(request: Request):
    _need_admin(request)
    n = services.run_reminders()
    return RedirectResponse(f"/admin?msg={quote(f'已檢查提醒，發送 {n} 則')}", status_code=303)


@app.get("/admin/request/{rid}", response_class=HTMLResponse)
def admin_request(request: Request, rid: int, error: str | None = None):
    me = _need_admin(request)
    d = services.admin_detail(rid)
    if not d:
        raise HTTPException(404)
    own = bool(me["soldier_id"]) and d["r"]["soldier_id"] == me["soldier_id"]  # 自己的申請
    return templates.TemplateResponse(request, "admin_detail.html",
                                      {**d, "error": error, "ai": copilot.latest("review", rid), "own": own})


@app.post("/admin/request/{rid}")
def admin_decide(request: Request, rid: int, action: str = Form(...), note: str = Form("")):
    _need_admin(request)
    try:
        services.admin_decide(rid, action, note)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/request/{rid}?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/admin/request/{rid}", status_code=303)


@app.post("/admin/request/{rid}/deputy")
def admin_set_deputy(request: Request, rid: int, deputy_id: int = Form(0)):
    _need_admin(request)
    try:
        services.set_deputy(rid, deputy_id or None)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/request/{rid}?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/admin/request/{rid}", status_code=303)


@app.post("/admin/request/{rid}/care")
def admin_mark_cared(request: Request, rid: int, note: str = Form("")):
    _need_admin(request)
    try:
        msg = services.mark_cared(rid, note)
    except services.ServiceError as e:
        msg = str(e)
    return RedirectResponse(f"/admin?msg={quote(msg)}", status_code=303)


# 後台 AI 助手（只提供建議，不會自動執行任何動作）
def _ai_json(fn, *args):
    try:
        return JSONResponse(fn(*args))
    except services.ServiceError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/admin/ai/review/{rid}")
def admin_ai_review(request: Request, rid: int):
    _need_admin(request)
    return _ai_json(copilot.review, rid)


@app.post("/admin/ai/plan")
def admin_ai_plan(request: Request, unit: int = Form(...), start: str = Form(...), end: str = Form(...)):
    _need_admin(request)
    return _ai_json(copilot.explain_plans, unit, start, end)


@app.post("/admin/ai/inquiry/{qid}")
def admin_ai_inquiry(request: Request, qid: int):
    _need_admin(request)
    return _ai_json(copilot.draft_reply, qid)


# AI 主動提醒（AI 提案 → 行政人員確認後才發送）
@app.get("/admin/proactive", response_class=HTMLResponse)
def admin_proactive(request: Request, msg: str | None = None, error: str | None = None):
    _need_admin(request)
    return templates.TemplateResponse(request, "admin_proactive.html", {
        "items": services.proactive_list(), "msg": msg, "error": error,
        "auto": config.PROACTIVE_AUTO_SEND, "auto_max": config.PROACTIVE_AUTO_MAX_PER_DAY})


@app.post("/admin/proactive/scan")
def admin_proactive_scan(request: Request):
    _need_admin(request)
    r = copilot.proactive_scan()
    msg = (f"AI 掃描完成：新增 {r['made']} 則提醒，其中 {r['sent']} 則 AI 已直接發送" if r["made"]
           else "AI 掃描完成：沒有新的情況需要提醒")
    return RedirectResponse(f"/admin/proactive?msg={quote(msg)}", status_code=303)


@app.post("/admin/proactive/{aid}")
def admin_proactive_decide(request: Request, aid: int, action: str = Form(...), message: str = Form("")):
    _need_admin(request)
    try:
        services.proactive_decide(aid, action == "send", message)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/proactive?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/admin/proactive?msg={quote('已發送' if action == 'send' else '已略過')}", status_code=303)


# 排休方案
@app.get("/admin/plan", response_class=HTMLResponse)
def admin_plan(request: Request, unit: int = 1, start: str | None = None, end: str | None = None,
               msg: str | None = None, error: str | None = None):
    _need_admin(request)
    start = start or date.today().isoformat()
    end = end or (date.today() + timedelta(days=30)).isoformat()
    try:
        plans = services.generate_plans(unit, start, end)
    except services.ServiceError as e:
        plans, error = [], str(e)
    return templates.TemplateResponse(request, "admin_plan.html", {
        "units": services.units(), "unit": unit, "start": start, "end": end, "plans": plans,
        "pending": services.pending_summary(), "msg": msg, "error": error})


@app.post("/admin/plan/apply")
def admin_plan_apply(request: Request, unit: int = Form(...), start: str = Form(...), end: str = Form(...),
                     key: str = Form(...)):
    _need_admin(request)
    q = f"unit={unit}&start={start}&end={end}"
    try:
        msg = services.apply_plan(unit, start, end, key)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/plan?{q}&error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/admin/plan?{q}&msg={quote(msg)}", status_code=303)


# 換休
@app.get("/admin/swaps", response_class=HTMLResponse)
def admin_swaps(request: Request, error: str | None = None):
    _need_admin(request)
    return templates.TemplateResponse(request, "admin_swaps.html", {"swaps": services.admin_swaps(), "error": error})


@app.post("/admin/swaps/{sid}")
def admin_swap_decide(request: Request, sid: int, action: str = Form(...), note: str = Form("")):
    _need_admin(request)
    try:
        services.admin_decide_swap(sid, action == "approve", note)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/swaps?error={quote(str(e))}", status_code=303)
    return RedirectResponse("/admin/swaps", status_code=303)


# 公告
@app.get("/admin/announcements", response_class=HTMLResponse)
def admin_announcements(request: Request, msg: str | None = None, error: str | None = None):
    _need_admin(request)
    return templates.TemplateResponse(request, "admin_announcements.html", {
        "items": services.announcements(), "units": services.units(), "msg": msg, "error": error})


@app.post("/admin/announcements")
def admin_announce(request: Request, title: str = Form(""), content: str = Form(""), source: str = Form(""),
                   unit_id: int = Form(0)):
    _need_admin(request)
    try:
        services.create_announcement(title, content, source, unit_id or None)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/announcements?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/admin/announcements?msg={quote('公告已發送')}", status_code=303)


# 使用者問題
@app.get("/admin/inquiries", response_class=HTMLResponse)
def admin_inquiries(request: Request, error: str | None = None):
    _need_admin(request)
    return templates.TemplateResponse(request, "admin_inquiries.html", {"items": services.admin_inquiries(), "error": error})


@app.post("/admin/inquiries/{qid}")
def admin_answer(request: Request, qid: int, answer: str = Form("")):
    _need_admin(request)
    try:
        services.answer_inquiry(qid, answer)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/inquiries?error={quote(str(e))}", status_code=303)
    return RedirectResponse("/admin/inquiries", status_code=303)


# 成效指標
@app.get("/admin/metrics", response_class=HTMLResponse)
def admin_metrics(request: Request):
    _need_admin(request)
    return templates.TemplateResponse(request, "admin_metrics.html",
                                      {"m": services.metrics(), "c": copilot.collaboration_metrics(),
                                       "d": services.stats_dashboard()})


# 排休月曆、國定假日、Excel 月報
@app.get("/admin/calendar", response_class=HTMLResponse)
def admin_calendar(request: Request, unit: int = 1, month: str = "", msg: str | None = None, error: str | None = None):
    _need_admin(request)
    cal = services.month_calendar(unit, month)
    return templates.TemplateResponse(request, "admin_calendar.html", {
        "units": services.units(), "unit": unit, "cal": cal,
        "holidays": services.holidays_list(int(cal["ym"][:4])), "msg": msg, "error": error})


@app.post("/admin/holidays")
def admin_holiday(request: Request, action: str = Form(...), day: str = Form(""), name: str = Form(""),
                  unit: int = Form(1), month: str = Form("")):
    _need_admin(request)
    back = f"/admin/calendar?unit={unit}&month={quote(month)}"
    try:
        m = services.add_holiday(day, name) if action == "add" else services.remove_holiday(day)
    except services.ServiceError as e:
        return RedirectResponse(f"{back}&error={quote(str(e))}#holidays", status_code=303)
    return RedirectResponse(f"{back}&msg={quote(m)}#holidays", status_code=303)


@app.get("/admin/report")
def admin_report(request: Request, month: str = ""):
    _need_admin(request)
    name, data = services.monthly_report(month)
    log.info("%s 下載了月報 %s", request.state.admin_name, name)
    return Response(content=data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=\"leave-report.xlsx\"; filename*=UTF-8''{quote(name)}"})


@app.get("/admin/files/{name}")
def admin_file(request: Request, name: str):
    _need_admin(request)
    path = (UPLOAD_DIR / name).resolve()
    if path.parent != UPLOAD_DIR.resolve() or not path.exists():
        raise HTTPException(404)
    return FileResponse(path)


@app.get("/admin/staffing")
def admin_staffing(request: Request, unit: int = 1):
    """舊的「人力行事曆」已併入排休月曆，舊網址直接轉過去。"""
    _need_admin(request)
    return RedirectResponse(f"/admin/calendar?unit={unit}", status_code=303)


@app.get("/admin/soldiers", response_class=HTMLResponse)
def admin_soldiers(request: Request, code_for: int | None = None, code: str | None = None,
                   msg: str = "", error: str = ""):
    _need_admin(request)
    return templates.TemplateResponse(request, "admin_soldiers.html", {
        "soldiers": services.all_soldiers(), "code_for": code_for, "code": code, "units": services.units_overview(),
        "msg": msg, "error": error, "quota": services.quota_map(), "changes": services.person_changes(),
    })


@app.post("/admin/soldiers/{sid}/edit")
def admin_edit_soldier(request: Request, sid: int, name: str = Form(""), rank: str = Form(""), role: str = Form(""),
                       unit_id: int = Form(0)):
    _need_admin(request)
    try:
        return RedirectResponse(f"/admin/soldiers?msg={quote(services.update_person(sid, name, rank, role, unit_id or None))}",
                                status_code=303)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/soldiers?error={quote(str(e))}", status_code=303)


@app.post("/admin/units/add")
def admin_add_unit(request: Request, name: str = Form(""), min_on_duty: int = Form(0)):
    _need_admin(request)
    try:
        services.add_unit(name, min_on_duty)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/soldiers?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/admin/soldiers?msg={quote(f'已新增單位「{name.strip()}」。')}", status_code=303)


@app.post("/admin/units/{uid}/min")
def admin_unit_min(request: Request, uid: int, min_on_duty: int = Form(...)):
    _need_admin(request)
    try:
        services.set_unit_min(uid, min_on_duty)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/soldiers?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/admin/soldiers?msg={quote('最低留守人數已更新。')}", status_code=303)


@app.post("/admin/soldiers/add")
def admin_add_soldier(request: Request, name: str = Form(""), rank: str = Form(""), role: str = Form(""),
                      unit_id: int = Form(0), unit_name: str = Form(""), honor: int = Form(5), comfort: int = Form(3)):
    _need_admin(request)
    try:
        sid = services.add_soldier(name, rank, role, unit_id, honor, comfort, "" if unit_id else unit_name)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/soldiers?error={quote(str(e))}", status_code=303)
    msg = f"已新增 #{sid} {name.strip()}，請按他的「產生綁定碼」讓他綁定 LINE。"
    return RedirectResponse(f"/admin/soldiers?msg={quote(msg)}", status_code=303)


@app.post("/admin/soldiers/{sid}/quota")
def admin_set_quota(request: Request, sid: int, honor: int = Form(0), comfort: int = Form(0), reason: str = Form("")):
    _need_admin(request)
    try:
        return RedirectResponse(f"/admin/soldiers?msg={quote(services.set_quota(sid, honor, comfort, reason))}",
                                status_code=303)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/soldiers?error={quote(str(e))}", status_code=303)


@app.post("/admin/soldiers/{sid}/remove")
def admin_remove_soldier(request: Request, sid: int):
    _need_admin(request)
    try:
        name = services.remove_soldier(sid)
    except services.ServiceError as e:
        return RedirectResponse(f"/admin/soldiers?error={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/admin/soldiers?msg={quote(f'已移除 {name}。')}", status_code=303)


@app.post("/admin/soldiers/{sid}/code")
def admin_bind_code(request: Request, sid: int):
    _need_admin(request)
    code = services.generate_bind_code(sid)
    return RedirectResponse(f"/admin/soldiers?code_for={sid}&code={code}", status_code=303)


@app.post("/admin/soldiers/{sid}/unbind")
def admin_unbind(request: Request, sid: int):
    _need_admin(request)
    services.unbind(sid)
    return RedirectResponse("/admin/soldiers", status_code=303)


# ---------- 首頁與 LINE 模擬器（開發測試用） ----------

@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request, "index.html", {"dev": DEV_MODE, "line": LINE_ENABLED})


if DEV_MODE:
    @app.get("/dev/chat", response_class=HTMLResponse)
    def dev_chat(request: Request):
        return templates.TemplateResponse(request, "dev_chat.html", {"soldiers": services.all_soldiers()})

    @app.post("/dev/api/chat")
    def dev_api_chat(data: dict = Body(...)):  # 一般 def：AI 呼叫會在執行緒池跑，不會卡住伺服器
        uid = f"dev-{data['user']}"
        return JSONResponse({"reply": handle_text(uid, data.get("text", ""))})

    @app.get("/dev/api/notifications")
    def dev_notifications(user: str):
        s = services.soldier_by_line(f"dev-{user}")
        if not s:
            return JSONResponse([])
        conn = db.connect()
        rows = conn.execute(
            "SELECT id, message, created_at FROM notifications WHERE soldier_id=? ORDER BY id DESC LIMIT 20",
            (s["id"],),
        ).fetchall()
        conn.close()
        return JSONResponse([dict(r) for r in rows])
