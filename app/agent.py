"""排休小助理 AI Agent：本機 AI 模型（Ollama）+ 工具呼叫（function calling）。

分工（報告「AI 和程式的分工」）：
每一則訊息都走同一個 Agent 迴圈（最多 5 步）：
  1. AI 決定：選一個要呼叫的功能（function calling），並抓出假別、人名、編號等參數。
     Ollama 會強制輸出符合格式的 JSON，所以只會選到存在的功能。
     日期由 dateparse.py 用程式換算（小模型常把星期幾算錯）。
  2. 程式執行：services.py 查資料庫、算假期、檢查人力。答案只有一個的事情一律由程式算。
  3. AI 觀察結果再決定：完成了就結束；還有事要做就呼叫下一個功能；失敗了就換個做法（例如找別的日期）。
     AI 只能從前一步列出的選項挑編號（不能自己編日期）；AI 自己規劃出來的「申請、取消、轉交」先問使用者。
  4. AI 講成人話：把程式回傳的結果改寫成親切的回覆。
     安全檢查：回覆裡出現結果中沒有的數字、漏掉資訊、或用了簡體字 → 改用程式的標準回覆。
     連結一律由程式附上，AI 不會產生網址。
  規定問答：先從知識庫（RAG）找出條文，AI 只能根據條文回答；不確定時建議轉交行政人員。
"""
import json
import logging
import re
import time
from datetime import date, timedelta

import httpx

from . import dateparse, rag, services
from .config import AI_DISABLED, AI_PHRASE, OLLAMA_MODEL, OLLAMA_URL

log = logging.getLogger("agent")
WEEKDAYS = "一二三四五六日"

# ---------- 可以被 AI 呼叫的功能（function calling） ----------

FUNCTIONS = {
    "get_leave_balance": "查詢剩餘假期（還有幾天假）",
    "search_leave_rules": "詢問休假規定、特殊假（婚假、喪假、陪產假）怎麼請、要附什麼文件",
    "ask_admin": "要把問題轉給行政人員（例如「幫我問行政人員」「我要問人」）",
    "check_dates": "問某幾天能不能休、人力夠不夠（還沒說要申請）",
    "suggest_dates": "請系統建議什麼時候休假比較好（例如「下個月想休三天，什麼時候好」）",
    "apply_leave": "要申請休假（「幫我申請」「我要請假」「我想休」）",
    "list_my_applications": "查詢申請進度、狀態、代理人",
    "cancel_application": "取消某一筆申請",
    "request_swap": "想換休（和同職務的人互換休假日期；可以指定對象，也可以請系統幫忙找）",
    "respond_swap": "回覆別人的換休請求（同意換休 / 拒絕換休）",
    "report_handover": "回報已經完成工作交接（休假的本人或代理人都可以回報）",
    "report_return": "收假回報已經回到營區（已返營）",
    "latest_announcements": "查詢最新公告、颱風或突發狀況通知",
    "greeting": "打招呼、道謝",
    "other": "和休假無關的問題",
}

# ---------- 給 AI 的說明：每一步選一個工具，看到結果再決定下一步 ----------

FINISH = "finish"
LATER_FUNCS = [f for f in FUNCTIONS if f not in ("greeting", "other", "request_swap", "respond_swap",
                                                  "report_handover", "report_return")]  # 牽涉其他人的事，只能由使用者明確要求


def _allowed(steps: list[dict]) -> list[str]:
    """這一步可以選的工具：第一步不能結束；做成功或正在等使用者補資料的工具，不能再選一次。"""
    if not steps:
        return list(FUNCTIONS)
    done = {st["call"]["function"] for st in steps if _status(st) in ("成功", "缺資料")}
    return [f for f in LATER_FUNCS if f not in done] + [FINISH]


def _step_schema(actions: list[str]) -> dict:
    return {
        "type": "object",
        "properties": {
            "thought": {"type": "string", "description": "20 個字以內的判斷"},
            "action": {"type": "string", "enum": actions},
            "leave_type": {"type": "string", "enum": [*services.LEAVE_TYPES, ""]},
            "request_id": {"type": "integer"},
            "person_name": {"type": "string"},
            "accept": {"type": "boolean"},
            "choice": {"type": "integer"},
        },
        "required": ["thought", "action", "leave_type", "request_id", "person_name", "accept", "choice"],
    }


def _ex(thought, action, leave_type="", request_id=0, person_name="", accept=False, choice=0) -> str:
    return json.dumps({"thought": thought, "action": action, "leave_type": leave_type, "request_id": request_id,
                       "person_name": person_name, "accept": accept, "choice": choice}, ensure_ascii=False)


AGENT_PROMPT = """你是休假系統「排休小助理」的 AI Agent。你要一步一步完成使用者的要求：
每一步選一個功能（工具）來呼叫，看到【已完成的步驟】的結果後，再決定下一步。只輸出 JSON。

可以呼叫的功能：
""" + "\n".join(f"- {k}：{v}" for k, v in FUNCTIONS.items()) + """
- finish：使用者的要求都完成了、需要使用者回答問題、或做不到時選這個（第一步不能選）

怎麼決定下一步：
1. 使用者要求的每一件事都做完了 → finish。只問一件事就只做一步。
2. 使用者還要求了別的事（例如「然後幫我申請」「把草稿取消」「人力夠的話就申請」）→ 選下一個功能。
3. 想申請但還沒有日期（結果在問「想休哪幾天」）→ 先 suggest_dates 找人力夠的日期，再 apply_leave。
4. 申請失敗（例如太晚申請、人力不足）→ 先 suggest_dates 找可以的日期；找到日期後 → apply_leave（choice 選 1），讓使用者確認要不要改這天。
   假期天數不夠、日期重疊這種換日期也解決不了的失敗 → finish（結果裡已經說明原因），不要轉給行政人員。
5. 規定裡沒寫到，而使用者想知道答案 → ask_admin。
6. 做成功的功能不要再做一次；使用者沒要求的事不要做。

判斷時以【使用者的話】為主；「前面的對話」只用來理解「那天」「那就申請」這種接續的說法。

參數規則：
- leave_type：使用者說出的假別（榮譽假、慰勞假、事假、病假、婚假、喪假、陪產假），沒說就填 ""。
- request_id：使用者提到的編號（「取消 5 號」→5、「同意換休 3」→3），沒有就填 0。
- person_name：換休對象的「人名」，沒有說人名就填 ""（職務、階級不是人名，例如「通信」「上兵」都填 ""）。
- accept：同意填 true，其他填 false。
- choice：要用前一步列出的第幾個選項（從 1 開始）。依使用者的偏好挑（例如「週末」「越早越好」「月底」「草稿」），沒有偏好就選 1；沒有選項填 0。
- thought：用 20 個字以內寫下你的判斷。

範例（第一步）：
我還剩幾天假 → """ + _ex("問餘額", "get_leave_balance") + """
婚假可以請幾天 → """ + _ex("問規定", "search_leave_rules", "婚假") + """
下個月想休三天什麼時候比較好 → """ + _ex("要建議日期", "suggest_dates") + """
我想休假 → """ + _ex("要申請，還沒說日期", "apply_leave") + """
12/30 → """ + _ex("只給日期，先查人力", "check_dates") + """
休假可以出國嗎？不知道的話幫我問行政人員 → """ + _ex("先查規定", "search_leave_rules") + """
我想申請12/23到12/24的榮譽假 → """ + _ex("有日期和假別，直接申請", "apply_leave", "榮譽假") + """
下個月找人力夠的三天幫我申請榮譽假 → """ + _ex("先找日期再申請", "suggest_dates", "榮譽假") + """
12/25人力夠的話就幫我請慰勞假 → """ + _ex("先查人力", "check_dates", "慰勞假") + """
看一下我的申請，把草稿取消 → """ + _ex("先看申請清單", "list_my_applications") + """
我想跟李大華換休 → """ + _ex("要換休", "request_swap", person_name="李大華") + """
我要換休，幫我找同職務的人 → """ + _ex("要換休，請系統找人", "request_swap") + """
同意換休 2 → """ + _ex("同意換休", "respond_swap", request_id=2, accept=True) + """
有颱風嗎 → """ + _ex("問公告", "latest_announcements") + """
今天天氣如何 → """ + _ex("和休假無關", "other") + """

範例（之後的步驟）：
使用者「我還剩幾天假」，已完成 get_leave_balance → """ + _ex("已回答", FINISH) + """
使用者「下個月找人力夠的三天幫我申請榮譽假」，已完成 suggest_dates（有選項）→ """ + _ex("找到日期，接著申請", "apply_leave", "榮譽假", choice=1) + """
使用者「下個月找週末的兩天幫我請慰勞假」，已完成 suggest_dates（選項 2 是週六到週日）→ """ + _ex("選週末那段", "apply_leave", "慰勞假", choice=2) + """
使用者「幫我申請明天的榮譽假」，已完成 apply_leave（失敗：要在 3 天前申請）→ """ + _ex("太晚了，找可以的日期", "suggest_dates", "榮譽假") + """
使用者「幫我申請明天的榮譽假」，已完成 apply_leave（失敗）、suggest_dates（有選項）→ """ + _ex("找到可以的日期，請他確認", "apply_leave", "榮譽假", choice=1) + """
使用者「休假可以出國嗎？不知道的話幫我問行政人員」，已完成 search_leave_rules（結果：規定裡沒有寫到）→ """ + _ex("規定沒寫，轉給行政人員", "ask_admin") + """
使用者「婚假可以請幾天」，已完成 search_leave_rules（已回答）→ """ + _ex("已回答", FINISH) + """
使用者「看一下我的申請，把草稿取消」，已完成 list_my_applications（選項 1 是已核准、選項 2 是草稿）→ """ + _ex("取消草稿那筆", "cancel_application", choice=2)


PHRASE_PROMPT = """你是「排休小助理」，要把【系統結果】改寫成給官兵的 LINE 回覆。
規則：
1. 只能使用系統結果裡的資訊，不可以新增或更改任何數字、日期、假別、人名、編號。
2. 系統結果裡的每一項資訊都要保留，不可以省略。
3. 日期保持 YYYY-MM-DD 的寫法。
4. 不要寫任何網址（系統會自動附上連結）。
5. 一律使用台灣繁體中文，口氣親切簡潔，不要使用 Markdown 符號（**、#）。列點用「・」。"""

ANSWER_PROMPT = """你是「排休小助理」。只能根據下面提供的【規定】回答使用者的問題，用台灣繁體中文，三到五句話以內，口氣親切。
規定裡沒有寫的事情，就只回答「規定裡沒有寫到」，不可以自己編。
不要使用 Markdown 符號（**、#），不要附任何網址。"""

SIMPLIFIED = set("这们个说请时间对应发无为现进还么样关于过来后实单处问题门见长东车马")


def has_simplified(text: str) -> bool:
    """有沒有簡體字：繁體中文常用字都在 Big5（cp950）裡，簡體字（张、这、们…）大多不在。"""
    for c in text:
        if "一" <= c <= "鿿":
            if c in SIMPLIFIED or not c.encode("cp950", errors="ignore"):
                return True
    return False


class Ask(str):
    """需要使用者補充資訊（反問使用者）的回覆。"""


# ---------- 對話記憶：只記最近幾句，讓 AI 看得懂「那就幫我申請」 ----------

_sessions: dict[int, dict] = {}
SESSION_IDLE = 30 * 60
HISTORY_TURNS = 3


def _session(soldier_id: int) -> dict:
    s = _sessions.get(soldier_id)
    now = time.time()
    if not s or now - s["last"] > SESSION_IDLE:
        s = {"turns": [], "slots": {}, "pending": False, "last": now}
        _sessions[soldier_id] = s
    s["last"] = now
    return s


def reset_session(soldier_id: int) -> None:
    _sessions.pop(soldier_id, None)


# ---------- 呼叫 Ollama ----------

class AIUnavailable(Exception):
    pass


def _ollama(messages: list, schema: dict | None = None, num_predict: int = 300) -> str:
    body = {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "stream": False,
        "keep_alive": "30m",  # 模型留在記憶體 30 分鐘，下一則不用重新載入
        "options": {"temperature": 0, "num_ctx": 4096, "num_predict": num_predict},
    }
    if schema:
        body["format"] = schema  # 強制輸出符合格式的 JSON
    try:
        r = httpx.post(f"{OLLAMA_URL}/api/chat", json=body, timeout=180)
    except httpx.HTTPError as e:
        raise AIUnavailable(f"連不上 Ollama：{e}") from e
    if r.status_code == 404:
        raise AIUnavailable(f"找不到模型 {OLLAMA_MODEL}，請先執行 ollama pull {OLLAMA_MODEL}")
    if r.status_code != 200:
        raise AIUnavailable(f"Ollama 錯誤 {r.status_code}：{r.text[:200]}")
    return r.json()["message"]["content"]


# ---------- AI 決定這一步要呼叫哪個功能（function calling） ----------

# 只問公告：「公告」「最新公告」「有公告嗎」「有颱風嗎」
ABROAD = re.compile(r"出國|國外|海外|出境|日本|韓國|泰國|越南|美國|歐洲|香港|澳門|新加坡|菲律賓|大陸|馬來西亞|印尼")
ANNOUNCE_INTENT = re.compile(r"^(看|查|最新|有|有沒有|單位)?\s*(公告|颱風)(嗎|呢|了嗎|消息|通知)?[?？。!！]*$")
SWAP_INTENT = re.compile(r"換休|換假|互換.{0,4}假|交換.{0,4}假")
ADMIN_INTENT = re.compile(r"行政|問人|找人問|長官|幹部|幫我問|轉給|轉交")
WHICH_DAYS = re.compile(r"(可以|能)休哪(幾)?天|哪(幾)?天(可以|能)休|什麼時候(可以|能|比較好)休|哪(幾)?天(比較)?好")
APPLY_INTENT = re.compile(r"(我要|我想|幫我|想要|要|想)(請|申請|休|放)")
# 和休假有關的字：AI 判斷成「無關」時，改成先查規定（例如「收假要幾點前回來」）
LEAVE_CONTEXT = re.compile(r"假|收假|返營|回營|營區|交接|代理人|排休|換休|放假")
LEAVE_WORDS = re.compile(r"請假|休假|想休|要休|申請|假$|[榮慰事病婚喪]\S?假|陪產")


def admin_intended(text: str, steps: list[dict]) -> bool:
    """可以轉給行政人員的情況：使用者自己說要問行政人員，或這次已經查過規定（規定裡沒寫到）。"""
    return bool(ADMIN_INTENT.search(text)) or any(
        st["call"]["function"] == "search_leave_rules" and re.search(r"沒有寫到|找不到", str(st["template"]))
        for st in steps)  # 規定已經回答了，就不用再問要不要轉給行政人員


def decide(soldier_id: int, text: str, steps: list[dict]) -> dict:
    s = _session(soldier_id)
    past = "\n".join(f"使用者：{u}\n小助理：{b[:100]}" for u, b in s["turns"][-HISTORY_TURNS:])
    user = f"前面的對話：\n{past or '（無）'}\n\n【使用者的話】{text}"
    if steps:
        user += "\n\n【已完成的步驟】\n" + "\n\n".join(_observation(i, st) for i, st in enumerate(steps, 1))
    raw = _ollama([{"role": "system", "content": AGENT_PROMPT}, {"role": "user", "content": user}],
                  schema=_step_schema(_allowed(steps)), num_predict=160)
    try:
        d = json.loads(raw)
    except json.JSONDecodeError:
        log.warning("AI 輸出不是 JSON：%s", raw[:200])
        d = {}
    allowed = _allowed(steps)
    ai_said = d.get("action")
    if d.get("action") not in allowed:
        d["action"] = "other" if not steps else FINISH
    if not steps:  # 意思很明確的說法，不讓小模型選錯
        if (WHICH_DAYS.search(text) or (re.search(r"連假|連休", text) and not dateparse.parse_dates(text))) \
                and d["action"] in ("check_dates", "apply_leave", "other", "ask_admin"):
            d["action"] = "suggest_dates"
        elif (APPLY_INTENT.search(text) and dateparse.parse_leave_type(text) and not re.search(r"嗎|？|\?|什麼時候|哪(幾)?天", text)
              and d["action"] in ("other", "ask_admin", "search_leave_rules", "check_dates")):
            # 明說要請某種假：直接申請（申請本身會檢查人力和日期），不要先回「人力足夠」再說不能請
            d["action"] = "apply_leave"
    if not steps and SWAP_INTENT.search(text) and not re.search(r"同意|拒絕|嗎|？|\?|怎麼|如何|規定", text) \
            and d["action"] != "request_swap":
        d["action"] = "request_swap"  # 「幫我找通信的人換休」這種說法，小模型常判斷成無關的事
    if not steps and ABROAD.search(text) and not dateparse.parse_dates(text) and d["action"] != "ask_admin":
        d["action"] = "search_leave_rules"  # 問出國的事，先查「休假出國」規定，小模型常判斷成無關或直接申請
    if not steps and d["action"] == "other" and LEAVE_CONTEXT.search(text):
        d["action"] = "search_leave_rules"  # 小模型判斷成無關，但問的是休假的事 → 先查規定
    if not steps and ANNOUNCE_INTENT.search(text.strip()):
        d["action"] = "latest_announcements"  # 只打「公告」兩個字，小模型常判斷成無關的事
    if steps and steps[-1]["call"]["function"] == "apply_leave" and _status(steps[-1]) == "失敗" \
            and re.search(r"天前提出|已經過去", str(steps[-1]["template"])) and d["action"] not in (FINISH, "suggest_dates"):
        d["action"] = "suggest_dates"  # 太晚申請或日期已過：找之後可以休的日期，不要回「人力足夠」讓人以為可以請
    if steps and d["action"] == "cancel_application" and "取消" not in text:
        d["action"] = FINISH  # 只是查進度，沒說要取消 → 不主動問要不要取消
    if steps and d["action"] == "apply_leave" and not (re.search(r"(我要|我想|幫我|想要|要)(請|申請|休)", text)
                                                      or re.search(r"申請|請假|幫我請", text)):
        d["action"] = FINISH  # 只問建議日期，沒說要申請 → 不主動問要不要申請
    if d["action"] == "ask_admin" and not admin_intended(text, steps):
        # 使用者沒說要問行政人員、也不是查完規定找不到答案 → 不能自己決定轉給行政人員
        log.info("AI 想轉給行政人員，但使用者沒有這個意思：%s", text)
        d["action"] = FINISH if steps else ("apply_leave" if LEAVE_WORDS.search(text) else "other")
    log.info("AI 第 %d 步：%s → %s（%s）", len(steps) + 1, text, d["action"], d.get("thought", ""))
    services.record_ai_check("intent", ai_said == d["action"],
                             "" if ai_said == d["action"] else
                             f"AI 選「{FUNC_LABEL.get(ai_said, ai_said or '無效')}」，規則改成「{FUNC_LABEL.get(d['action'], '結束回覆')}」")
    return d


def fill_arguments(soldier_id: int, call: dict, text: str) -> dict:
    """日期、天數、假別由程式從原文解析（比小模型準）；說「那就幫我申請」時沿用上一次提到的。"""
    s = _session(soldier_id)
    last = s["slots"]
    refers = bool(dateparse.REFERS_BACK.search(text.strip()))
    dates = dateparse.parse_dates(text)
    lt = dateparse.parse_leave_type(text) or (call.get("leave_type") if call.get("leave_type") in text else "")

    # 正在回答追問（例如只回「慰勞假」）→ 一定是在申請
    if s["pending"] and (dates or lt) and call["function"] not in (
            "get_leave_balance", "list_my_applications", "cancel_application", "search_leave_rules"):
        call["function"] = "apply_leave"
    # 只說「我想休假」，沒有任何新資訊 → 清掉舊的，重新詢問
    if call["function"] == "apply_leave" and not (dates or lt or refers or s["pending"]):
        last.clear()

    carry = refers or s["pending"]
    if dates:
        call["start_date"], call["end_date"] = dates
    elif carry and last.get("start_date"):
        call["start_date"], call["end_date"] = last["start_date"], last["end_date"]
    else:
        call["start_date"] = call["end_date"] = ""
    call["leave_type"] = lt or (last.get("leave_type", "") if carry else "")
    call["days"] = dateparse.parse_days(text)
    call["period"] = dateparse.parse_period(text)

    # 編號：以原文中的數字為準
    # 「取消 12/28 的申請」「取消 12月28號」的數字是日期，不是編號
    m = re.search(r"#\s*(\d+)|(?<![\d/／\-.月])(\d+)\s*號|(?:換休|取消|交接完成)\s*(?:單)?\s*(\d+)(?!\s*[\d/／\-.月日號])", text)
    if m:
        call["request_id"] = int(next(g for g in m.groups() if g))
    elif not re.search(r"\d", text) or (dates and call["function"] in ("cancel_application", "report_handover")):
        call["request_id"] = 0  # 「12/18 那筆」的 18 是日期，不是申請編號
    if call["function"] == "respond_swap":
        call["accept"] = not re.search(r"拒絕|不同意|不要|不換|不行", text)

    for k in ("leave_type", "start_date", "end_date"):
        if call.get(k):
            last[k] = call[k]
    s["pending"] = call["function"] == "apply_leave" and not (call["leave_type"] and call["start_date"])
    return call


def admin_question(text: str) -> str:
    """從「休假可以出國嗎？不知道的話幫我問行政人員」取出真正的問題。"""
    q = re.sub(r"[，,。；;]?\s*(如果|若)?(不知道|不確定|找不到|沒寫)?的話.*$", "", text)
    q = re.sub(r"^\s*(好|好的|好啊|好喔|嗯|ok|OK)[，,。！!\s]*", "", q)  # 「好，幫我…」的「好」不是問題的一部分
    q = re.sub(r"幫我|問一下|轉給|轉交|行政人員|行政|長官|問人|我要問|我想問|直接問|請問|那就", "", q)
    q = q.strip(" ，,。：:?？!！")
    # 只剩「可以嗎」「這個我想」這種沒有內容的話 → 不是問題本身
    return "" if re.fullmatch(r"(可以|能|這個|那個|我|我想|想|嗎|呢|一下|直接|你)*", q) else q


# ---------- 步驟 2：程式執行，產生「結果」與「標準回覆」 ----------

def _lines(items) -> str:
    return "\n".join(f"・{x}" for x in items)


def execute(soldier, call: dict, text: str) -> tuple[dict | None, str, list[str]]:
    """回傳 (給 AI 改寫的結果, 程式的標準回覆, 要附上的連結)。結果為 None 表示不需要 AI 改寫。"""
    sid = soldier["id"]
    f = call["function"]
    lt, start, end = call.get("leave_type", ""), call.get("start_date", ""), call.get("end_date", "")
    end = end or start
    rid = int(call.get("request_id") or 0)
    s = _session(sid)
    try:
        if f == "get_leave_balance":
            bal = services.balances(sid)
            tpl = "你目前的假期：\n" + _lines(
                f"{b['假別']}：可申請 {b['可申請天數']} 天" + (f"（另有 {b['申請中預扣']} 天申請中）" if b["申請中預扣"] else "")
                for b in bal)
            return {"剩餘假期": bal}, tpl, []

        if f == "search_leave_rules":
            s["last_question"] = text
            q = re.sub(r"[，,。；;]?\s*(如果|若)?(不知道|不確定|找不到|沒寫)?的話.*$", "", text)
            return None, answer_rules(q if "出國" in q or not ABROAD.search(q) else "休假出國 " + q), []

        if f == "ask_admin":
            q = admin_question(text)
            q = q if len(q) >= 4 else s.get("last_question", "")
            if not q:
                return None, Ask("請問要問行政人員什麼問題？例如「幫我問行政人員：休假期間可以出國嗎」。"), []
            out = services.create_inquiry(sid, q)
            return out, f"已把你的問題轉給行政人員（問題編號 {out['問題編號']}）：\n「{q}」\n回覆後會用 LINE 通知你。", []

        if f == "check_dates":
            if not start:
                return None, Ask("請問你想看哪幾天？例如「12/25 到 12/26 人力夠嗎」。"), []
            r = services.check_dates(sid, start, end)
            if r["人力是否足夠"]:
                tpl = f"{r['日期']} 單位留守人力足夠。\n要申請的話，跟我說要休哪一種假就可以了。"
            else:
                tpl = (f"{'、'.join(r['人力不足的日期'])} 單位留守人力可能不足。\n"
                       f"可以考慮：{'、'.join(r['建議替代日期']) or '附近找不到合適的日期'}")
            return r, tpl, []

        if f == "suggest_dates":
            days = call.get("days") or (
                (date.fromisoformat(end) - date.fromisoformat(start)).days + 1 if start else 0)
            example = ""
            if not days:  # 沒說休幾天：問「哪天」就找 1 天，其他先以 2 天為例，不用再追問
                days = 1 if re.search(r"哪一?天", text) and "幾" not in text else 2
                example = f"（你沒說要休幾天，先以 {days} 天為例；想休幾天可以直接告訴我）\n"
            frm, to = (call.get("period") or (None, None))
            if start and not call.get("period"):
                frm, to = start, (date.fromisoformat(start) + timedelta(days=21)).isoformat()
            r = services.suggest_dates(sid, days, frm, to, lt, weekend=dateparse.wants_weekend(text))
            cond = "（包含週末或國定假日）" if r.get("條件") else ""
            tpl = example + (f"在 {r['搜尋期間']} 之間，想休 {days} 天{cond}的話，這些日期單位人力足夠：\n"
                   + (_lines([_holiday_note(o) for o in r["建議日期"]]) if r["建議日期"] else "・這段期間找不到合適的日期，換個時間看看"))
            if r.get("提醒"):
                tpl += f"\n⚠ {r['提醒']}"
            if r["建議日期"]:
                tpl += "\n想申請的話，告訴我日期和假別就可以了。"
            return r, tpl, []

        if f == "apply_leave":
            if not lt and not start:
                return None, Ask(f"好的！請告訴我要休哪一種假（{'、'.join(services.LEAVE_TYPES)}），以及哪幾天。"), []
            if not lt:
                return None, Ask(f"請問 {start}{'' if end == start else ' ~ ' + end} 要休哪一種假？（{'、'.join(services.LEAVE_TYPES)}）"), []
            if not start:
                return None, Ask(f"請問{lt}想休哪幾天？例如「下週五」或「12/25 到 12/26」。"), []
            out = services.create_draft(sid, lt, start, end)
            link = out.pop("表單連結")
            tpl = (f"已幫你建立申請 #{out['申請編號']}：{out['假別']} {out['日期']}\n"
                   f"還沒送出喔！請開啟下面的表單確認並送出（{out['需要準備']}）。")
            if out.get("人力不足的日期"):
                tpl += (f"\n⚠ {'、'.join(out['人力不足的日期'])} 單位留守人力可能不足，行政人員可能請你調整。"
                        + (f"\n可以考慮：{'、'.join(out['建議替代日期'])}" if out["建議替代日期"] else ""))
            s["pending"] = False
            return out, tpl, [link]

        if f == "reschedule":  # 只在使用者回覆 AI 主動提醒時使用，AI 不能自己選
            return None, services.reschedule_request(sid, rid, start, end), []

        if f == "list_my_applications":
            reqs = services.my_requests(sid)
            if not reqs:
                return None, "目前沒有任何申請紀錄。", []
            links = []
            parts = []
            for r in reqs[:5]:
                line = f"#{r['申請編號']} {r['假別']} {r['日期']}：{r['狀態']}"
                if "行政人員說明" in r:
                    line += f"\n  說明：{r['行政人員說明']}"
                if "代理人" in r:
                    line += f"\n  代理人：{r['代理人']}，交接：{r['交接']}"
                if "表單連結" in r:
                    line += f"\n  表單：{r['表單連結']}"
                parts.append(line)
            return None, "你最近的申請：\n" + "\n".join(parts), links

        if f == "cancel_application":
            if not rid and start:  # 「12/18 那筆我不休了」：用日期找是哪一筆
                rid = services.request_on_date(sid, start) or 0
                if not rid:
                    return None, f"找不到 {start} 的申請。可以先問「我的申請進度」看編號。", []
            if not rid:
                return None, Ask("請問要取消哪一筆？請告訴我申請編號（可以先問「我的申請進度」看編號）。"), []
            return None, services.cancel_request(sid, rid), []

        if f == "request_swap":
            name = (call.get("person_name") or "").strip()
            if not name or name not in text or not services.unit_member(sid, name):
                return None, _swap_options(sid, rid or None), []
            out = services.request_swap(sid, name, rid or None)
            tpl = (f"已送出換休單 {out['換休單']}：\n你的 {out['你的休假']} ↔ {out['對象']}的 {out['對方的休假']}\n"
                   f"{out['下一步']}。")
            return out, tpl, []

        if f == "respond_swap":
            if not rid:
                return None, Ask("請告訴我換休單的編號，例如「同意換休 2」或「拒絕換休 2」。"), []
            return None, services.respond_swap(sid, rid, bool(call.get("accept"))), []

        if f == "report_handover":
            return None, services.mark_handover(sid, rid or None), []

        if f == "report_return":
            return None, services.report_return(sid), []

        if f == "latest_announcements":
            ann = services.latest_announcements(sid)
            if not ann:
                return None, "目前沒有新的公告。有颱風或突發狀況時，系統會用 LINE 通知你。", []
            tpl = "最新公告：\n" + "\n".join(f"📢 {a['標題']}（{a['時間'][:16]}）\n{a['內容']}" for a in ann)
            tpl += "\n\n是否調整休假或返營，依權責人員決定，請留意幹部通知。"
            return None, tpl, []

        if f == "greeting":
            if re.search(r"謝|感謝|感恩|thx|thank", text, re.I):
                return None, "不客氣！有休假的事情隨時找我 😊", []
            return None, f"{soldier['name']} 你好！我可以幫你查假期、回答規定、建議休假日期、申請休假、查進度和換休。", []
    except services.ServiceError as e:
        return {"錯誤": str(e)}, str(e), []
    return None, OTHER_REPLY, []


OTHER_REPLY = ("我只能協助休假相關的事情喔！你可以這樣問我：\n"
               "・我還剩幾天假？\n・婚假要附什麼文件？\n・下個月想休三天，什麼時候比較好？\n"
               "・我想申請 12/25 到 12/26 的榮譽假\n・我的申請進度如何？\n・我要換休")


def answer_rules(question: str) -> str:
    hits = rag.search_rules(question)
    if not hits:
        return "規定裡找不到相關內容。要我幫你轉給行政人員嗎？請回覆「幫我問行政人員」。"
    context = "\n\n".join(f"【{h['標題']}】{h['內容']}" for h in hits)
    try:
        text = _ollama([
            {"role": "system", "content": ANSWER_PROMPT},
            {"role": "user", "content": f"【規定】\n{context}\n\n【問題】{question}"},
        ], num_predict=250)
        text = re.sub(r"https?://\S+", "", text).replace("**", "").strip()
        if not text or has_simplified(text):
            raise AIUnavailable("回答不合格")
    except AIUnavailable:
        text = f"【{hits[0]['標題']}】\n{hits[0]['內容']}"
    if "沒有寫到" in text:
        return text + "\n要我幫你轉給行政人員確認嗎？請回覆「幫我問行政人員」。"
    return f"{text}\n\n（依據：休假規定「{hits[0]['標題']}」）"


# ---------- 步驟 3：AI 把結果講成人話（含安全檢查） ----------

def _numbers(s: str) -> set[str]:
    return set(re.findall(r"\d+", s))


def phrase(result: dict, template: str, text: str) -> str:
    facts = json.dumps(result, ensure_ascii=False)
    try:
        out = _ollama([
            {"role": "system", "content": PHRASE_PROMPT},
            {"role": "user", "content": f"使用者問：{text}\n\n【系統結果】\n{facts}\n\n【參考寫法】\n{template}"},
        ], num_predict=300)
    except AIUnavailable:
        return template
    out = re.sub(r"https?://\S+", "", out).replace("**", "").replace("#", "＃").strip()
    allowed = _numbers(facts) | _numbers(template) | _numbers(text)
    needed = _numbers(template) - {"0"}
    reasons = []
    if not out:
        reasons.append("空白")
    if _numbers(out) - allowed:
        reasons.append(f"出現結果中沒有的數字 {_numbers(out) - allowed}")
    if needed - _numbers(out):
        reasons.append(f"漏掉資訊 {needed - _numbers(out)}")
    if has_simplified(out):
        reasons.append("使用簡體字")
    days = dateparse.dates_in(facts + template)
    if days:
        reasons += dateparse.weekday_problems(out, days, holidays=services.holiday_set(days))
    services.record_ai_check("phrase", not reasons, "、".join(reasons))
    if reasons:
        log.info("AI 改寫未通過檢查（%s），改用標準回覆", "、".join(reasons))
        return template
    return out.replace("＃", "#")


# ---------- Agent 迴圈：AI 決定 → 程式執行 → AI 看結果再決定，直到完成 ----------

MAX_STEPS = 5
WRITE_FUNCS = {"apply_leave", "cancel_application", "ask_admin"}  # 會改資料：AI 自己規劃的步驟，一定先問使用者
TERMINAL = {"greeting", "other", "latest_announcements", "request_swap", "respond_swap", "report_handover", "report_return",
            "ask_admin", "cancel_application"}  # 做完就結束的動作
FUNC_LABEL = {"get_leave_balance": "查假期", "search_leave_rules": "查規定", "ask_admin": "轉給行政人員",
              "check_dates": "查人力", "suggest_dates": "找建議日期", "apply_leave": "申請休假",
              "list_my_applications": "查申請", "cancel_application": "取消申請", "request_swap": "換休",
              "respond_swap": "回覆換休", "report_handover": "回報交接", "report_return": "回報返營", "latest_announcements": "查公告",
              "greeting": "打招呼", "other": "其他"}
YES = re.compile(r"^\s*(好|好的|好啊|好喔|確認|確定|是|是的|對|可以|ok|OK|要|麻煩|嗯|沒問題|申請吧|幫我申請|就這樣)", re.I)
NO = re.compile(r"不用|不要|算了|先不|不申請|不取消|^\s*no\b", re.I)
ACK = re.compile(r"^\s*(好|好的|好喔|好啊|ok|OK|嗯|嗯嗯|了解|知道了|收到)[!！。.～~ ]*$")
NOACK = re.compile(r"^\s*(不用|不用了|不要|算了|沒事|沒有了|先不用)[!！。.～~ ]*$")


def _status(st: dict) -> str:
    if st.get("confirm"):
        return "等使用者確認"
    if st["result"] and "錯誤" in st["result"]:
        return "失敗"
    if isinstance(st["template"], Ask):
        return "缺資料"
    return "成功"


def _observation(i: int, st: dict) -> str:
    out = f"{i}. {st['call']['function']}（{_status(st)}）\n結果：{st['template'][:400]}"
    if st["options"]:
        out += "\n選項：\n" + "\n".join(f"  {j}. {o}" for j, o in enumerate(st["options"], 1))
    return out


def _holiday_note(opt: str) -> str:
    """選項後面標出碰到的國定假日，例如「2027-01-01 ~ 2027-01-02（開國紀念日）」。"""
    ds = [date.fromisoformat(x) for x in re.findall(r"\d{4}-\d{2}-\d{2}", opt)]
    if not ds:
        return opt
    names = list(dict.fromkeys(services.holiday_map(min(ds), max(ds)).values()))
    return f"{opt}（{'、'.join(names)}）" if names else opt


def _with_weekday(opt: str) -> str:
    """選項加上星期幾（和國定假日），AI 才挑得出「週末」「連假」那一段。"""
    ds = [date.fromisoformat(x) for x in re.findall(r"\d{4}-\d{2}-\d{2}", opt)]
    hol = services.holiday_map(min(ds), max(ds)) if ds else {}

    def label(m):
        d = date.fromisoformat(m.group())
        return f"{m.group()}（{WEEKDAYS[d.weekday()]}{'・' + hol[d] if d in hol else ''}）"
    return re.sub(r"\d{4}-\d{2}-\d{2}", label, opt)


def _options(sid: int, f: str, result: dict | None) -> list[str]:
    """這一步產生的「選項」。下一步 AI 只能用編號挑，不能自己編日期或編號。"""
    if result and "錯誤" in result:
        return []
    if f == "suggest_dates" and result:
        return [_with_weekday(o) for o in result.get("建議日期", [])]
    if f == "check_dates" and result:
        opts = [result["日期"]] if result["人力是否足夠"] else list(result.get("建議替代日期", []))
        return [_with_weekday(o) for o in opts]
    if f == "list_my_applications":
        return [f"#{r['申請編號']} {r['假別']} {r['日期']}：{r['狀態']}" for r in services.my_requests(sid)[:5]]
    return []


def _next_call(prev: dict, d: dict, text: str, steps: list[dict]) -> dict:
    """下一步的參數：沿用前一步，再套用 AI 挑的選項。AI 給的假別、人名要真的出現在使用者的話裡才採用。"""
    call = {**prev, "function": d["action"]}
    lt = d.get("leave_type") or ""
    if lt and (lt in text or dateparse.parse_leave_type(text) == lt):
        call["leave_type"] = lt
    if d.get("person_name") and d["person_name"] in text:
        call["person_name"] = d["person_name"]
    opts = next((st["options"] for st in reversed(steps) if st["options"]), [])
    choice = int(d.get("choice") or 0)
    if opts:
        opt = opts[choice - 1] if 1 <= choice <= len(opts) else opts[0]
        ds = re.findall(r"\d{4}-\d{2}-\d{2}", opt)
        if ds and call["function"] in ("apply_leave", "check_dates", "suggest_dates"):
            call["start_date"], call["end_date"] = ds[0], ds[-1]
        m = re.match(r"#(\d+)", opt)
        if m:
            call["request_id"] = int(m.group(1))
            call["_option"] = opt
    return call


STATUS_WORDS = {"草稿": "草稿", "還沒送出": "草稿", "未送出": "草稿", "待審核": "待審核", "退回": "退回補件"}


def _check_cancel(call: dict, text: str) -> None:
    """取消前先檢查：AI 挑的那一筆真的能取消，而且是使用者說的那一種（例如「草稿」）。"""
    opt = call.get("_option", "")
    status = opt.rsplit("：", 1)[-1] if "：" in opt else ""
    want = next((v for k, v in STATUS_WORDS.items() if k in text), None)
    if want and status and status != want:
        raise services.ServiceError(f"你目前沒有「{want}」狀態的申請，所以沒有要取消的。")
    if status and status not in services.CANCELLABLE:
        raise services.ServiceError(f"申請 #{call['request_id']} 目前是「{status}」，不能自己取消，請聯絡行政人員。")


def _confirm_text(call: dict) -> str | None:
    """AI 自己規劃出來、會改資料的動作，先問使用者。參數不齊（沒辦法確認）時回傳 None。"""
    f = call["function"]
    if f == "apply_leave" and call.get("start_date"):
        s, e = call["start_date"], call.get("end_date") or call["start_date"]
        rng = s if s == e else f"{s} ~ {e}"
        if call.get("leave_type"):
            return (f"👉 要幫你申請 {rng} 的{call['leave_type']}嗎？\n"
                    "回覆「好」就幫你建立申請（之後還要在表單按送出），回覆「不用」就不申請。")
        return (f"👉 要幫你申請 {rng} 嗎？請回覆假別（{'、'.join(services.LEAVE_TYPES)}），"
                "我就幫你建立申請；回覆「不用」就不申請。")
    if f == "cancel_application" and call.get("request_id"):
        return f"👉 要取消申請 #{call['request_id']} 嗎？回覆「好」確認，回覆「不用」就不取消。"
    if f == "ask_admin":
        return "👉 要幫你把這個問題轉給行政人員嗎？回覆「好」就轉交，回覆後會用 LINE 通知你。"
    return None


def run_agent(soldier, text: str) -> tuple[str, list[str]]:
    """一個訊息的完整處理：AI 每一步選一個功能，程式執行，AI 看結果決定下一步，最多 MAX_STEPS 步。"""
    sid = soldier["id"]
    s = _session(sid)
    steps: list[dict] = []
    call: dict = {}
    for _ in range(MAX_STEPS):
        try:
            d = decide(sid, text, steps)
        except AIUnavailable:
            if not steps:
                raise
            break
        act = d["action"]
        # 做成功的、或已經在等使用者補資料的功能，不再做一次（失敗的可以換參數再試）
        if act == FINISH or any(st["call"]["function"] == act and _status(st) in ("成功", "缺資料")
                                for st in steps):
            break
        if not steps:
            call = fill_arguments(sid, {**d, "function": act}, text)
        else:
            call = _next_call(call, d, text, steps)
            if act in WRITE_FUNCS:
                q = _confirm_text(call)
                # 送不出去的申請（太晚申請、天數超過…）不要問使用者，讓 AI 看到錯誤再換個做法
                if q and act in ("apply_leave", "cancel_application"):
                    try:
                        if act == "cancel_application":
                            _check_cancel(call, text)
                        elif call.get("leave_type"):
                            services.validate_draft(sid, call["leave_type"], call["start_date"],
                                                    call.get("end_date") or call["start_date"])
                    except services.ServiceError as e:
                        steps.append({"call": call, "result": {"錯誤": str(e)}, "template": str(e),
                                      "links": [], "options": []})
                        continue
                if q:
                    s["confirm"] = {"call": dict(call), "text": text}
                    s["pending"] = False
                    steps.append({"call": call, "result": None, "template": q, "links": [], "options": [],
                                  "confirm": True})
                    break
        result, tpl, links = execute(soldier, call, text)
        steps.append({"call": call, "result": result, "template": tpl, "links": links,
                      "options": _options(sid, call["function"], result)})
        if call["function"] == "apply_leave" and result and "錯誤" not in result:
            break  # 申請建好了，不用再做別的
        if call["function"] in TERMINAL or isinstance(tpl, Ask):
            break  # 缺資料就先問使用者，不要自己換別的功能繼續做（例如轉給行政人員）

    for st in steps:  # 記住這次談到的日期與假別，下一句說「那就幫我申請」時可以沿用
        for k in ("leave_type", "start_date", "end_date"):
            if st["call"].get(k):
                s["slots"][k] = st["call"][k]
    return _compose(steps, text), [st["call"]["function"] for st in steps]


def _compose(steps: list[dict], text: str) -> str:
    if len(steps) == 1 or all(_status(st) == "缺資料" for st in steps):
        st = steps[-1]
        result, tpl = st["result"], st["template"]
        # 長清單（例如 5 個建議日期）AI 改寫很慢又容易漏，直接用標準回覆
        use_ai = result is not None and "錯誤" not in result and AI_PHRASE and tpl.count("\n") <= 4
        reply = phrase(result, tpl, text) if use_ai else str(tpl)
        return reply + ("\n" + "\n".join(st["links"]) if st["links"] else "")
    mark = {"等使用者確認": "（等你確認）", "失敗": "（不行）", "缺資料": "（缺資料）", "成功": ""}
    trace = " → ".join(FUNC_LABEL.get(st["call"]["function"], st["call"]["function"]) + mark[_status(st)]
                       for st in steps)
    parts = []
    for i, st in enumerate(steps):
        last = i == len(steps) - 1
        if isinstance(st["template"], Ask) and not last:
            continue  # 後面的步驟已經解決了，不用再問使用者
        tpl = str(st["template"])
        if not last:
            tpl = "\n".join(l for l in tpl.splitlines() if not re.match(r"(想|要)申請的話|要我幫你轉給行政人員", l))
        parts.append(tpl + ("\n" + "\n".join(st["links"]) if st["links"] else ""))
    return f"🤖 我分成 {len(steps)} 步處理：{trace}\n\n" + "\n\n".join(parts)


SWAP_PICK = re.compile(r"^\s*(?:換休|選|選擇|第)?\s*(\d{1,2})\s*(?:個|號)?\s*[。.!！]?\s*$")


def _swap_options(sid: int, my_request_id: int | None) -> "Ask":
    """系統幫忙找換休對象：同單位、同職務、同階級類別，天數一樣。只列日期，選了編號才送出。"""
    s = _session(sid)
    mine = services.my_future_leaves(sid)
    if not my_request_id and len(mine) > 1:  # 好幾筆休假 → 先問要拿哪一筆換
        s.pop("swap_pick", None)
        s["swap_mine"] = [r["id"] for r in mine]
        return Ask("你有好幾筆還沒開始的休假，要拿哪一筆來換？\n"
                   + "\n".join(f"{i}. #{r['id']} {r['leave_type']} {_with_weekday(r['dates'])}（{r['days']} 天，{r['status']}）"
                                for i, r in enumerate(mine, 1))
                   + "\n回覆編號就好，例如「1」。")
    s.pop("swap_mine", None)
    c = services.swap_candidates(sid, my_request_id)
    who = f"同單位、職務「{c['role']}」、同為{c['rank_class']}"
    if not c["options"]:
        s.pop("swap_pick", None)
        other = ""
        if len(mine) > 1:  # 這一筆找不到，可以換另一筆試試
            s["swap_mine"] = [r["id"] for r in mine]
            other = "\n要拿其他休假試試的話，回覆編號：" + "、".join(
                f"{i}（#{r['id']} {r['dates']}）" for i, r in enumerate(mine, 1) if r["id"] != c["my_request_id"])
        return Ask(f"目前找不到可以和你換的休假。\n你的{c['leave_type']} {c['my_dates']}（{c['days']} 天），"
                   f"系統找的是{who}、也排了 {c['days']} 天休假的人（符合職務和階級的有 {c['peers']} 人）。"
                   "之後有人排了假，可以再說一次「我要換休」。" + other)
    s["swap_pick"] = {"my": c["my_request_id"], "options": [o["request_id"] for o in c["options"]]}
    return Ask(f"你的{c['leave_type']} {c['my_dates']}（{c['days']} 天）可以和這些日期互換（{who}的同仁）：\n"
               + "\n".join(f"{i}. {_with_weekday(o['dates'])}" for i, o in enumerate(c["options"], 1))
               + "\n想換哪一個？回覆編號就好，例如「1」。選好後我會通知對方，對方同意、主管核准後才會互換。")


def handle_swap_pick(soldier, text: str) -> str | None:
    """上一則列了換休的日期 → 這一則回覆編號就送出換休單。"""
    s = _session(soldier["id"])
    mine = s.get("swap_mine")
    if mine and (m := SWAP_PICK.match(text)):
        i = int(m.group(1))
        if not 1 <= i <= len(mine):
            return f"請回覆 1 到 {len(mine)} 的編號。"
        s.pop("swap_mine", None)
        try:
            return _swap_options(soldier["id"], mine[i - 1])
        except services.ServiceError as e:
            return str(e)
    pick = s.get("swap_pick")
    m = SWAP_PICK.match(text) if pick else None
    if not m:
        return None
    i = int(m.group(1))
    if not 1 <= i <= len(pick["options"]):
        return f"請回覆 1 到 {len(pick['options'])} 的編號。"
    s.pop("swap_pick", None)
    try:
        out = services.request_swap(soldier["id"], my_request_id=pick["my"], their_request_id=pick["options"][i - 1])
    except services.ServiceError as e:
        return str(e)
    return (f"已送出換休單 {out['換休單']}：\n你的 {out['你的休假']} ↔ {out['對象']}的 {out['對方的休假']}\n"
            f"{out['下一步']}。")


def handle_confirm(soldier, text: str) -> str | None:
    """上一則問了「要幫你申請嗎？」→ 這一則由程式判斷是同意、拒絕、還是在講別的事。"""
    s = _session(soldier["id"])
    conf = s.pop("confirm", None)
    alert = None
    if not conf:
        alert = services.proactive_open(soldier["id"])  # AI 主動提醒後等待回覆（存在資料庫，隔幾小時回也可以）
        if not alert:
            return None
        call = ({"function": "reschedule", "request_id": alert["request_id"]} if alert["kind"] == "shortage"
                else {"function": "apply_leave", "leave_type": alert["leave_type"]})
        conf = {"call": {**call, "start_date": alert["new_start"], "end_date": alert["new_end"]}, "text": ""}
    call = conf["call"]
    short = len(text.strip()) <= 8 and not dateparse.parse_dates(text)
    if not short:
        return None  # 有日期或是一整句話 → 是新的要求，照一般流程處理（原本的提議作廢）
    lt = dateparse.parse_leave_type(text)
    if NO.search(text):
        if alert:
            services.proactive_reply(alert["id"], "不用")
            return "好的，維持原本的安排。謝謝你回覆！"
        return "好的，先不處理。還有什麼需要幫忙的嗎？"
    if call["function"] == "apply_leave" and (lt or (YES.match(text) and call.get("leave_type"))):
        call["leave_type"] = lt or call["leave_type"]
    elif not YES.match(text):
        return None  # 使用者在講別的事 → 照一般流程處理
    elif call["function"] == "apply_leave" and not call.get("leave_type"):
        s["confirm"] = conf
        return f"請問要用哪一種假？（{'、'.join(services.LEAVE_TYPES)}）"
    if alert:
        services.proactive_reply(alert["id"], "好")
    _, tpl, links = execute(soldier, call, conf.get("text") or text)
    return tpl + ("\n" + "\n".join(links) if links else "")


# ---------- 主流程 ----------

def chat(soldier, text: str) -> str:
    """處理一則使用者訊息，回傳要回覆的文字。"""
    t0 = time.time()
    sid = soldier["id"]
    mode = "keyword" if AI_DISABLED else "ai"

    picked = handle_swap_pick(soldier, text)
    if picked is not None:
        _session(sid)["turns"].append((text, picked))
        services.record_interaction(sid, "request_swap", int((time.time() - t0) * 1000), mode)
        return picked
    _session(sid).pop("swap_pick", None)  # 沒有回編號、改講別的事 → 之前列的換休選項作廢
    _session(sid).pop("swap_mine", None)

    confirmed = handle_confirm(soldier, text)
    if confirmed is not None:
        _session(sid)["turns"].append((text, confirmed))
        services.record_interaction(sid, "confirm", int((time.time() - t0) * 1000), mode)
        return confirmed

    funcs = None
    if ACK.match(text):  # 單純回「好」「收到」，又沒有待確認的事
        reply, funcs = "好的！還有什麼需要幫忙的嗎？", ["greeting"]
    elif NOACK.match(text):
        reply, funcs = "好的，有需要再找我。", ["greeting"]
    elif not AI_DISABLED:
        try:
            reply, funcs = run_agent(soldier, text)
        except AIUnavailable as e:
            log.error("本機 AI 無法使用（%s），改用關鍵字模式", e)
            mode = "keyword"
    if funcs is None:
        reply, func = keyword_reply(soldier, text)
        funcs = [func]
    _session(sid)["turns"].append((text, reply))
    services.record_interaction(sid, funcs[0] if len(funcs) == 1 else "multi_step",
                                int((time.time() - t0) * 1000), mode)
    return reply


# ---------- 沒有 AI 時的關鍵字模式（Ollama 沒開時的備案） ----------

MENU = (
    "我可以幫你（回覆編號，或照格式輸入）：\n"
    "1. 查假期\n2. 查進度\n"
    "3. 申請 榮譽假 2026-12-25 2026-12-26\n"
    "4. 建議 3 天（找人力足夠的日期）\n"
    "5. 規定 婚假\n6. 問行政 你的問題\n"
    "7. 取消 申請編號\n8. 換休（系統幫你找同職務的人）／換休 對方姓名\n"
    "9. 同意換休 編號 / 拒絕換休 編號\n10. 交接完成\n11. 公告\n12. 已返營（收假回營後回報）\n13. 假期疑問（對自己的假期天數有疑問）"
)


def keyword_reply(soldier, text: str) -> tuple[str, str]:
    """回傳 (回覆, 功能名稱)。"""
    t = text.strip()
    fake = {"function": "other", "request_id": 0, "person_name": "", "accept": False, "leave_type": "",
            "start_date": "", "end_date": "", "days": 0, "period": None}
    rules = [
        (r"^(同意|拒絕)換休\s*#?(\d+)", lambda m: {"function": "respond_swap", "accept": m.group(1) == "同意",
                                                  "request_id": int(m.group(2))}),
        (r"^換休\s*(\S+)", lambda m: {"function": "request_swap", "person_name": m.group(1)}),
        (r"換休|換假", lambda m: {"function": "request_swap", "person_name": ""}),
        (r"^交接完成\s*#?(\d*)", lambda m: {"function": "report_handover", "request_id": int(m.group(1) or 0)}),
        (r"^(我)?(已經?)?返營", lambda m: {"function": "report_return"}),
        (r"^取消\s*#?(\d+)", lambda m: {"function": "cancel_application", "request_id": int(m.group(1))}),
        (r"^申請\s*(\S+假)\s+(\S+)(?:\s+(\S+))?", lambda m: {"function": "apply_leave", "leave_type": m.group(1),
                                                         "start_date": m.group(2), "end_date": m.group(3) or m.group(2)}),
        (r"^建議\s*(\d+)\s*天?", lambda m: {"function": "suggest_dates", "days": int(m.group(1))}),
        (r"^問行政\s*(.+)", lambda m: {"function": "ask_admin"}),
        (r"^規定", lambda m: {"function": "search_leave_rules"}),
        (r"公告|颱風", lambda m: {"function": "latest_announcements"}),
        (r"進度|狀態", lambda m: {"function": "list_my_applications"}),
        (r"假期|餘額|剩", lambda m: {"function": "get_leave_balance"}),
    ]
    for pattern, build in rules:
        m = re.search(pattern, t)
        if m:
            call = {**fake, **build(m)}
            if call["function"] == "search_leave_rules":
                hits = rag.search_rules(t.removeprefix("規定"))
                return (f"【{hits[0]['標題']}】\n{hits[0]['內容']}" if hits else "找不到相關規定，請輸入「問行政 你的問題」。"), call["function"]
            if call["function"] == "ask_admin":
                t = m.group(1)
            _session(soldier["id"])["last_question"] = t
            _, tpl, links = execute(soldier, call, t)
            return tpl + ("\n" + "\n".join(links) if links else ""), call["function"]
    return MENU, "other"
