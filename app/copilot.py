"""行政人員的 AI 助手（人機協作：AI 提案，人做決定）。

1. 審核助手：程式先算出事實（人力、餘額、文件、公平性），AI 寫摘要並從「規則允許的選項」中提出建議。
2. 方案說明：AI 用白話比較排休方案 A、B，建議選哪一個。
3. 回覆草稿：AI 依規定知識庫擬一份回覆，行政人員修改後才送出。

原則：
- AI 不做決定，也不會自動送出；所有按鈕都由行政人員按。
- 數字、人名由程式算好交給 AI，AI 的文字若出現結果中沒有的數字或簡體字，就改用程式寫好的摘要。
- 事由內容是敏感資料，不交給 AI，只告訴 AI「有沒有填」。
- 每次建議都記錄下來，成效指標頁計算「行政人員採納 AI 建議的比例」。
"""
import difflib
import json
import logging
import re
from datetime import date

from . import config, dateparse, db, rag, services
from .agent import AIUnavailable, _numbers, _ollama, has_simplified

log = logging.getLogger("copilot")

DECISIONS = {"核准": "核准", "退回補件": "退回補件", "建議改期": "請他改期", "駁回": "駁回"}  # 建議 → 審核紀錄的動作

STYLE = "用台灣繁體中文，口氣專業簡潔，不要使用 Markdown 符號（**、#），不可以新增或更改任何數字、日期、人名。"


def _save(kind: str, ref_id: int | None, recommendation: str, text: str) -> None:
    conn = db.connect()
    conn.execute("INSERT INTO ai_suggestions (kind, ref_id, recommendation, text) VALUES (?,?,?,?)",
                 (kind, ref_id, recommendation, text))
    conn.close()


def latest(kind: str, ref_id: int):
    conn = db.connect()
    row = conn.execute("SELECT * FROM ai_suggestions WHERE kind=? AND ref_id=? ORDER BY id DESC LIMIT 1",
                       (kind, ref_id)).fetchone()
    conn.close()
    return row


def _fix_names(text: str) -> str:
    """小模型常把人名寫成簡體（张家玮）。和資料庫裡的人名比對：只差在簡體字的地方，就改回正確的寫法。"""
    conn = db.connect()
    names = [r[0] for r in conn.execute("SELECT name FROM soldiers")]
    conn.close()
    simp = lambda c: "一" <= c <= "鿿" and not c.encode("cp950", errors="ignore")
    for name in names:
        n = len(name)
        i = 0
        while i + n <= len(text):
            w = text[i:i + n]
            if w != name and any(a == b for a, b in zip(w, name)) and all(a == b or simp(a) for a, b in zip(w, name)):
                text = text[:i] + name + text[i + n:]
            i += 1
    return text


def _checked(text: str, facts: str) -> str | None:
    """AI 文字的安全檢查：不可出現事實裡沒有的數字、不可用簡體字。"""
    text = re.sub(r"https?://\S+", "", text or "").replace("**", "").replace("#", "").strip()
    text = _fix_names(text)
    # 「三次」「四人」這種國字數字也要檢查
    cn = {"零": 0, "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    as_digits = re.sub(r"([零一二兩三四五六七八九十])(?=\s*[次人天筆位個])", lambda m: str(cn[m.group(1)]), text)
    bad = _numbers(as_digits) - _numbers(facts)
    fd = dateparse.dates_in(facts)
    wrong = dateparse.weekday_problems(text, fd, holidays=services.holiday_set(fd)) if fd else []
    services.record_ai_check("copilot", not (not text or bad or has_simplified(text) or wrong),
                             "、".join([*(["空白"] if not text else []), *([f"多出數字 {bad}"] if bad else []),
                                       *(["簡體字"] if has_simplified(text) else []), *wrong]))
    if not text or bad or has_simplified(text) or wrong:
        log.info("AI 助手輸出未通過檢查（數字 %s、簡體字 %s、星期 %s），改用程式摘要：%s",
                 bad, has_simplified(text), wrong, text[:120])
        return None
    return text


# ---------- 1. 審核助手 ----------

def review_facts(request_id: int) -> dict:
    d = services.admin_detail(request_id)
    if not d:
        raise services.ServiceError("找不到申請。")
    r = d["r"]
    bal = {b["假別"]: b for b in services.balances(r["soldier_id"])}.get(r["leave_type"], {})
    need_reason = services.REASON_REQUIRED.get(r["leave_type"])
    need_doc = services.DOCS_REQUIRED.get(r["leave_type"])
    issues = []
    if need_reason and not (r["reason"] or "").strip():
        issues.append(f"缺少{need_reason}")
    if need_doc and not r["attachment"]:
        issues.append(f"缺少證明文件（{need_doc}）")
    if bal.get("帳面餘額", 0) < r["days"]:
        issues.append(f"{r['leave_type']}餘額 {bal.get('帳面餘額', 0)} 天，不夠休 {r['days']} 天")
    short = [x for x in d["days"] if x["short"]]
    for x in short:
        issues.append(f"{x['date']} 核准後留守 {x['after']} 人，低於最低 {x['min_on_duty']} 人")

    # 公平性由程式判斷（小模型容易把「調整次數多的人該被保護」講反）
    fair = "人力足夠，不需要有人讓步。"
    yielder = None
    if short:
        others_p = [p for p in d["fairness"] if p["request_id"] != r["id"]]
        y = min(others_p, key=lambda p: p["adjust_count"]) if others_p else None
        if y and y["adjust_count"] < r["adjust_count"]:
            yielder = y
            fair = (f"同期間還有 {y['name']} 的申請（#{y['request_id']}）也還沒核准。{y['name']}過去被調整 "
                    f"{y['adjust_count']} 次，比{r['name']}的 {r['adjust_count']} 次少，依公平原則應由{y['name']}優先改期，"
                    f"{r['name']}這筆可以核准（核准前要先請{y['name']}改期，人力才會足夠）。")
        else:
            fair = (f"{r['name']}過去被調整 {r['adjust_count']} 次，"
                    + ("在同期間未核准的申請人中次數最少，" if others_p else "同期間沒有其他未核准的申請，")
                    + "依公平原則由這筆申請改期。")

    # 規則允許的建議（AI 只能從這裡挑，所以不會建議核准一筆缺文件或餘額不足的申請）
    if any(i.startswith("缺少") for i in issues):
        allowed = ["退回補件"]
    elif bal.get("帳面餘額", 0) < r["days"]:
        allowed = ["退回補件", "駁回"]
    elif short and yielder:
        allowed = ["核准"]
    elif short:
        allowed = ["建議改期"]
    else:
        allowed = ["核准"]

    others = [f"{p['name']}（過去被調整 {p['adjust_count']} 次，申請 #{p['request_id']}，{p['status']}）"
              for p in d["fairness"] if p["request_id"] != r["id"]]
    facts = {
        "申請": f"#{r['id']} {r['unit_name']} {r['name']}（{r['role']}），{r['leave_type']} "
                f"{r['start_date']} ~ {r['end_date']}，共 {r['days']} 天",
        "每天核准後留守人數": [f"{x['date']}：{x['after']} 人（最低 {x['min_on_duty']} 人）" for x in d["days"]],
        "假期餘額": f"{r['leave_type']}帳面餘額 {bal.get('帳面餘額', 0)} 天",
        "事由": ("已填寫" if (r["reason"] or "").strip() else "未填寫") + ("" if need_reason else "（此假別不必填）"),
        "證明文件": ("已上傳" if r["attachment"] else "未上傳") + ("" if need_doc else "（此假別不需要）"),
        "過去被調整次數": f"{r['adjust_count']} 次",
        "同期間其他未核准的申請人": others or ["無"],
        "替代日期": d["alternatives"] or ["無"],
        "發現的問題": issues or ["無"],
        "公平性判斷（程式算好的，照這個說）": fair,
    }
    return {"facts": facts, "allowed": allowed, "issues": issues, "r": r, "fair": fair}


def _review_template(f: dict) -> tuple[str, str]:
    r, issues, allowed = f["r"], f["issues"], f["allowed"]
    rec = allowed[0]
    if not issues:
        text = (f"{r['name']}申請{r['leave_type']} {r['days']} 天，每天核准後留守人力都達到最低標準，"
                f"餘額足夠，文件齊全。")
    else:
        text = "發現以下問題：" + "；".join(issues) + "。"
        if any(i.startswith("缺少") for i in issues) or "餘額" in "".join(issues):
            return rec, text
        text += f["fair"]
        if f["facts"]["替代日期"] != ["無"] and rec == "建議改期":
            text += "可建議改到：" + "、".join(f["facts"]["替代日期"]) + "。"
    return rec, text


def review(request_id: int) -> dict:
    f = review_facts(request_id)
    facts_json = json.dumps(f["facts"], ensure_ascii=False, indent=1)
    rec, text = _review_template(f)
    source = "rule"
    schema = {"type": "object", "properties": {
        "recommendation": {"type": "string", "enum": f["allowed"]},
        "summary": {"type": "string"}}, "required": ["recommendation", "summary"]}
    try:
        raw = _ollama([
            {"role": "system", "content":
                "你是協助行政人員審核休假的 AI 助手。根據【事實】寫 2 到 3 句審核摘要（120 字以內）："
                "先說人力與文件狀況，再說建議與理由。人力不足時，公平性照「公平性判斷」的內容說，不要自己推論。"
                "recommendation 填選項中的值。最後決定權在行政人員。" + STYLE},
            {"role": "user", "content": f"【事實】\n{facts_json}"},
        ], schema=schema, num_predict=500)
        out = json.loads(raw)
        summary = _checked(out.get("summary", ""), facts_json + text)
        if summary and out.get("recommendation") in f["allowed"]:
            rec, text, source = out["recommendation"], summary, "ai"
    except (AIUnavailable, json.JSONDecodeError) as e:
        log.warning("審核助手改用程式摘要：%s", e)
    _save("review", request_id, rec, text)
    return {"recommendation": rec, "text": text, "issues": f["issues"], "source": source}


# ---------- 2. 排休方案說明 ----------

def explain_plans(unit_id: int, start: str, end: str) -> dict:
    plans = services.generate_plans(unit_id, start, end)
    if not plans or not any(p["approve"] or p["adjust"] for p in plans):
        return {"recommendation": "", "text": "這段期間沒有待審核的申請，不需要排休方案。", "source": "rule"}
    facts = {}
    for p in plans:
        facts[p["name"]] = {
            "核准": [f"#{r['id']} {r['name']}（過去被調整 {r['adjust_count']} 次）" for r in p["approve"]] or ["無"],
            "請改期": [f"#{r['id']} {r['name']}（過去被調整 {r['adjust_count']} 次，改期後變 {r['adjust_count'] + 1} 次）"
                     for r in p["adjust"]] or ["無"],
            "改期後調整次數最多": f"{p['max_adjust_count']} 次",
        }
    facts_json = json.dumps(facts, ensure_ascii=False, indent=1)
    names = [p["name"] for p in plans]
    a, b = plans[0], plans[1]
    if {r["id"] for r in a["approve"]} == {r["id"] for r in b["approve"]}:
        return {"recommendation": names[0], "text": "兩個方案的結果相同，選哪一個都可以。", "source": "rule"}
    best = min(plans, key=lambda p: (p["max_adjust_count"], len(p["adjust"])))
    rec = best["name"]
    text = (f"{a['name']}請 {len(a['adjust'])} 人改期，改期後調整次數最多 {a['max_adjust_count']} 次；"
            f"{b['name']}請 {len(b['adjust'])} 人改期，最多 {b['max_adjust_count']} 次。"
            f"{rec}讓步的負擔比較平均。")
    source = "rule"
    schema = {"type": "object", "properties": {
        "recommendation": {"type": "string", "enum": names},
        "explanation": {"type": "string"}}, "required": ["recommendation", "explanation"]}
    try:
        raw = _ollama([
            {"role": "system", "content":
                "你是協助行政人員排休的 AI 助手。根據【兩個方案】，用 3 到 5 句話說明：兩個方案差在哪裡、"
                "誰會被請改期、對誰比較不公平，最後建議選哪一個並說明理由。"
                "公平的意思是：不要讓過去已經常被調整的人再讓步。最後決定權在行政人員。" + STYLE},
            {"role": "user", "content": f"【兩個方案】\n{facts_json}"},
        ], schema=schema, num_predict=350)
        out = json.loads(raw)
        expl = _checked(out.get("explanation", ""), facts_json + text)
        if expl:
            rec, text, source = out["recommendation"], expl, "ai"
    except (AIUnavailable, json.JSONDecodeError) as e:
        log.warning("方案說明改用程式摘要：%s", e)
    _save("plan", unit_id, rec, text)
    return {"recommendation": rec, "text": text, "source": source}


# ---------- 3. 回覆草稿 ----------

def draft_reply(inquiry_id: int) -> dict:
    conn = db.connect()
    q = conn.execute("SELECT * FROM inquiries WHERE id=?", (inquiry_id,)).fetchone()
    conn.close()
    if not q:
        raise services.ServiceError("找不到問題。")
    hits = rag.search_rules(q["question"])
    basis = [h["標題"] for h in hits]
    context = "\n\n".join(f"【{h['標題']}】{h['內容']}" for h in hits) or "（找不到相關規定）"
    text = ("您好，關於您的問題：規定中沒有明文說明，【請行政人員補充】。" if not hits else
            f"您好，依休假規定「{hits[0]['標題']}」：{hits[0]['內容'][:150]}")
    source = "rule"
    try:
        out = _ollama([
            {"role": "system", "content":
                "你是協助行政人員回覆官兵問題的 AI 助手。根據【規定】幫行政人員擬一份回覆草稿（2 到 4 句），"
                "開頭用「您好，」。規定裡沒寫到的部分，寫「【請行政人員補充】」，不可以自己編。"
                "這只是草稿，行政人員會修改後才送出。" + STYLE},
            {"role": "user", "content": f"【規定】\n{context}\n\n【官兵的問題】{q['question']}"},
        ], num_predict=300)
        checked = _checked(out, context + q["question"])
        if checked:
            text, source = checked, "ai"
    except AIUnavailable as e:
        log.warning("回覆草稿改用程式範本：%s", e)
    _save("inquiry", inquiry_id, "", text)
    return {"text": text, "basis": basis, "source": source}


# ---------- 人機協作指標 ----------

def collaboration_metrics() -> dict:
    conn = db.connect()
    # 審核：每筆申請最後一次 AI 建議 vs. 之後行政人員的第一個決定
    rows = conn.execute(
        "SELECT s.ref_id, s.recommendation, s.created_at FROM ai_suggestions s"
        " WHERE s.kind='review' AND s.id = (SELECT MAX(id) FROM ai_suggestions WHERE kind='review' AND ref_id=s.ref_id)"
    ).fetchall()
    reviewed = agreed = 0
    for row in rows:
        ev = conn.execute(
            "SELECT action FROM request_events WHERE request_id=? AND action IN ('核准','退回補件','請他改期','駁回')"
            " AND created_at >= ? ORDER BY id LIMIT 1", (row["ref_id"], row["created_at"])).fetchone()
        if ev:
            reviewed += 1
            agreed += DECISIONS.get(row["recommendation"]) == ev["action"]
    # 回覆草稿：行政人員送出的回覆和 AI 草稿有多像
    sims = []
    for row in conn.execute(
            "SELECT q.answer, s.text FROM inquiries q JOIN ai_suggestions s ON s.kind='inquiry' AND s.ref_id=q.id"
            " AND s.id = (SELECT MAX(id) FROM ai_suggestions WHERE kind='inquiry' AND ref_id=q.id)"
            " WHERE q.answer IS NOT NULL"):
        sims.append(difflib.SequenceMatcher(None, row["answer"], row["text"]).ratio())
    total = conn.execute("SELECT kind, COUNT(*) FROM ai_suggestions GROUP BY kind").fetchall()
    pro = {k: n for k, n in conn.execute("SELECT status, COUNT(*) FROM proactive_alerts GROUP BY status")}
    rep = {k: n for k, n in conn.execute(
        "SELECT reply, COUNT(*) FROM proactive_alerts WHERE reply IS NOT NULL GROUP BY reply")}
    auto = conn.execute("SELECT COUNT(*) FROM proactive_alerts WHERE sent_by='ai'").fetchone()[0]
    conn.close()
    return {
        "counts": {k: n for k, n in total},
        "review_decided": reviewed, "review_agreed": agreed,
        "review_agree_rate": round(agreed / reviewed * 100) if reviewed else None,
        "draft_used": len(sims),
        "draft_similarity": round(sum(sims) / len(sims) * 100) if sims else None,
        "pro_total": sum(pro.values()), "pro_sent": pro.get("已發送", 0), "pro_skipped": pro.get("已略過", 0),
        "pro_yes": rep.get("好", 0), "pro_no": rep.get("不用", 0), "pro_auto": auto,
    }


# ---------- 4. AI 主動提醒 ----------
# 程式每天找出「值得提醒的情況」→ AI 判斷要提醒誰、建議哪一天、怎麼說。
# 分級授權：「很久沒休假」只是關心、不改任何資料 → AI 直接發送（每天有上限，只發給已綁定的人）；
#           「人力不足：請你改期」要求某人讓步 → 一定要行政人員確認才發送。
# 使用者回覆「好」，系統才改日期或建立申請；回覆「不用」就什麼都不改。

MAX_UNUSED_PENDING = 3  # 「很久沒休假」的提醒，待確認的最多 3 則，避免一次洗版
_WD = "一二三四五六日"
_FOREIGN = re.compile(r"[぀-ヿ가-힯]")  # 日文假名、韓文（小模型偶爾會混進來）
_DATE_MENTION = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|(?:\d{1,2}\s*月\s*)?\d{1,2}\s*[日號]|\d{1,2}/\d{1,2}")
PROACTIVE_STYLE = ("用台灣繁體中文，稱呼對方用「你」，不要使用 Markdown 符號。"
                   "日期只能用【事實】裡寫的那幾天，照 YYYY-MM-DD 的寫法；不要說「週末」，除非建議的日期真的有週六或週日。")


def _wd(opt: str) -> str:
    ds = [date.fromisoformat(x) for x in re.findall(r"\d{4}-\d{2}-\d{2}", opt)]
    hol = services.holiday_map(min(ds), max(ds)) if ds else {}

    def label(m):
        d = date.fromisoformat(m.group())
        return f"{m.group()}（{_WD[d.weekday()]}{'・' + hol[d] if d in hol else ''}）"
    return re.sub(r"\d{4}-\d{2}-\d{2}", label, opt)


def _dates(opt: str) -> tuple[str, str]:
    ds = re.findall(r"\d{4}-\d{2}-\d{2}", opt)
    return ds[0], ds[-1]


def _expand(start: str, end: str) -> list[date]:
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    return [date.fromordinal(o) for o in range(s.toordinal(), e.toordinal() + 1)]


def _valid_message(text: str, days: list[date], numbers: set[str]) -> str | None:
    """主動提醒的文字檢查（比一般檢查更嚴格，因為會直接發給官兵）：
    1. 提到的每一個日期，都要是允許的那幾天（例如原本的日期、建議改到的日期）。
    2. 日期以外的數字，只能是允許的數字（剩幾天假、留守人數…）。
    3. 星期幾要寫對；建議的日期沒有週六日，就不能說「週末」「週六日」「星期六」。
    4. 不能有簡體字、日文、韓文。"""
    text = _fix_names(re.sub(r"https?://\S+", "", text or "").replace("**", "").replace("#", "").strip())
    if not text or has_simplified(text) or _FOREIGN.search(text):
        log.info("主動提醒文字不合格（空白或非繁體中文）：%s", text[:80])
        return None
    allowed_md = {(d.month, d.day) for d in days}
    month = None
    for m in _DATE_MENTION.finditer(text):
        nums = [int(x) for x in re.findall(r"\d+", m.group())]
        if "-" in m.group():
            md = (nums[1], nums[2])
        elif "/" in m.group():
            md = (nums[0], nums[1])
        elif "月" in m.group():
            md = (nums[0], nums[1])
        else:
            md = (month, nums[0]) if month else None
        if md is None or md not in allowed_md:
            log.info("主動提醒文字不合格（日期 %s 不在允許的日期中）：%s", m.group(), text[:80])
            return None
        month = md[0]
    rest = _DATE_MENTION.sub("", text)
    bad = _numbers(rest) - numbers
    if bad:
        log.info("主動提醒文字不合格（數字 %s）：%s", bad, text[:80])
        return None
    wrong = dateparse.weekday_problems(text, days, holidays=services.holiday_set(days))
    services.record_ai_check("proactive", not wrong, "、".join(wrong))
    if wrong:
        log.info("主動提醒文字不合格（%s）：%s", "、".join(wrong), text[:80])
        return None
    return text


def _propose_shortage(sit: dict) -> dict | None:
    fair = [c for c in sit["candidates"] if c["request_id"] in sit["fair_ids"]]
    if not fair:
        return None
    facts = {
        "情況": f"{sit['unit']} {sit['date']} 留守只剩 {sit['on_duty']} 人，低於最低 {sit['min_on_duty']} 人",
        "造成不足的未核准申請": [
            f"申請 #{c['request_id']} {c['name']}：{c['leave_type']} {c['dates']}，過去被調整 {c['adjust_count']} 次"
            for c in sit["candidates"]],
        "公平性（程式算好的）": "、".join(f"#{c['request_id']} {c['name']}" for c in fair)
                          + " 過去被調整的次數最少，比較適合請他改期。",
        "可以改到的日期": {f"#{c['request_id']}": [f"{i}. {_wd(a)}" for i, a in enumerate(c["alternatives"], 1)]
                     for c in fair},
    }
    facts_json = json.dumps(facts, ensure_ascii=False, indent=1)
    target, choice = fair[0], 1
    reason = f"{target['name']}過去被調整 {target['adjust_count']} 次，在這幾位中最少，依公平原則先請他考慮改期。"
    message = None
    source = "rule"
    schema = {"type": "object", "properties": {
        "request_id": {"type": "string", "enum": [str(c["request_id"]) for c in fair]},
        "choice": {"type": "integer", "description": "建議改到第幾個日期（從 1 開始）"},
        "reason": {"type": "string"},
        "message": {"type": "string"}}, "required": ["request_id", "choice", "reason", "message"]}
    try:
        raw = _ollama([
            {"role": "system", "content":
                "你是排休小助理的 AI，要主動發現人力問題並提出建議。根據【事實】決定："
                "request_id：要詢問哪一筆申請的主人改期（只能從公平性名單中選）；"
                "choice：建議他改到第幾個可改日期（挑離原本日期近的）；"
                "reason：給行政人員看的理由（1 句）；"
                "message：給那位官兵的 LINE 訊息（2 到 3 句，口氣客氣：說明哪一天人力不足、建議改到哪幾天，"
                "強調只是詢問、可以不改；不要寫回覆方式，系統會自動加上）。" + PROACTIVE_STYLE},
            {"role": "user", "content": f"【事實】\n{facts_json}"},
        ], schema=schema, num_predict=400)
        out = json.loads(raw)
        t = next((c for c in fair if str(c["request_id"]) == out.get("request_id")), fair[0])
        ch = int(out.get("choice") or 1)
        ch = ch if 1 <= ch <= len(t["alternatives"]) else 1
        s, e = _dates(t["alternatives"][ch - 1])
        o_s, o_e = _dates(t["dates"])
        days = _expand(s, e) + _expand(o_s, o_e) + [date.fromisoformat(sit["date"])]
        nums = {str(sit["on_duty"]), str(sit["min_on_duty"]), str(t["adjust_count"]), str(t["days"]),
                str(t["request_id"])}
        msg = _valid_message(out.get("message", ""), days, nums)
        why = _valid_message(out.get("reason", ""), days, nums)
        if msg and why:
            target, choice, message, reason, source = t, ch, msg, why, "ai"
    except (AIUnavailable, json.JSONDecodeError, ValueError) as e:
        log.warning("主動提醒（人力）改用程式範本：%s", e)
    alt = target["alternatives"][choice - 1]
    s, e = _dates(alt)
    if not message:
        message = (f"{target['name']}你好，{sit['date']} 單位留守人力不足。想請你考慮把 {target['dates']} 的"
                   f"{target['leave_type']}改到 {alt}，那幾天人力比較充足。這只是詢問，你可以選擇不改。")
    return {"kind": "shortage", "soldier_id": target["soldier_id"], "request_id": target["request_id"],
            "new_start": s, "new_end": e, "leave_type": target["leave_type"],
            "situation": facts["情況"], "reason": reason, "message": message, "source": source, "key": sit["key"]}


def _propose_unused(sit: dict, taken: set[str]) -> dict | None:
    options = [x for x in sit["suggestions"] if x not in taken]  # 不要把大家都推薦到同一天
    if not options:
        return None
    facts = {"人員": sit["name"], "假別": sit["leave_type"], "可申請天數": f"{sit['days_left']} 天",
             "未來 30 天": "沒有排任何休假",
             "人力足夠、可以休 2 天的日期": [f"{i}. {_wd(x)}" for i, x in enumerate(options, 1)]}
    facts_json = json.dumps(facts, ensure_ascii=False, indent=1)
    choice, source, message = 1, "rule", None
    reason = f"{sit['name']}的{sit['leave_type']}還有 {sit['days_left']} 天，未來 30 天沒有排休假。"
    schema = {"type": "object", "properties": {
        "remind": {"type": "boolean"}, "choice": {"type": "integer"},
        "reason": {"type": "string"}, "message": {"type": "string"}},
        "required": ["remind", "choice", "reason", "message"]}
    try:
        raw = _ollama([
            {"role": "system", "content":
                "你是排休小助理的 AI，要主動關心官兵的休假。根據【事實】決定："
                "remind：值不值得提醒他（假期剩比較多、很久沒休就值得）；"
                "choice：推薦第幾個日期（從 1 開始，有週六日的優先）；reason：給行政人員看的理由（1 句）；"
                "message：給官兵的 LINE 訊息（2 句，口氣親切：提到他還有幾天假、推薦的日期；不要寫回覆方式）。"
                + PROACTIVE_STYLE},
            {"role": "user", "content": f"【事實】\n{facts_json}"},
        ], schema=schema, num_predict=350)
        out = json.loads(raw)
        if out.get("remind") is False:
            log.info("AI 判斷不需要提醒 %s：%s", sit["name"], out.get("reason"))
            return None
        ch = int(out.get("choice") or 1)
        ch = ch if 1 <= ch <= len(options) else 1
        s, e = _dates(options[ch - 1])
        nums = {str(sit["days_left"]), "2", "30"}
        msg = _valid_message(out.get("message", ""), _expand(s, e), nums)
        why = _valid_message(out.get("reason", ""), _expand(s, e), nums)
        if msg and why:
            choice, message, reason, source = ch, msg, why, "ai"
    except (AIUnavailable, json.JSONDecodeError, ValueError) as e:
        log.warning("主動提醒（未休假）改用程式範本：%s", e)
    pick = options[choice - 1]
    s, e = _dates(pick)
    if not message:
        message = (f"{sit['name']}你好，你的{sit['leave_type']}還有 {sit['days_left']} 天，最近都還沒排休假。"
                   f"{pick} 單位人力充足，要不要考慮安排休息一下？")
    return {"kind": "unused", "soldier_id": sit["soldier_id"], "request_id": None, "new_start": s, "new_end": e,
            "leave_type": sit["leave_type"], "situation": f"{sit['name']}的{sit['leave_type']}還有 {sit['days_left']} 天，"
            "未來 30 天沒有排休假", "reason": reason, "message": message, "source": source, "key": sit["key"],
            "pick": pick}


def proactive_scan() -> dict:
    """掃描一次：找情況 → AI 提案 → 低風險的由 AI 直接發送，其他存成「待確認」。同一個情況不會重複提。"""
    made, skipped, sent = 0, 0, 0
    pending_unused = [a for a in services.proactive_list("待確認") if a["kind"] == "unused"]
    taken = services.proactive_recent_dates("unused")  # 不要把大家都推薦到同一天
    room = MAX_UNUSED_PENDING - len(pending_unused)
    auto_room = config.PROACTIVE_AUTO_MAX_PER_DAY - services.proactive_auto_sent_today()
    for sit in services.proactive_situations():
        if services.proactive_exists(sit["key"]):
            continue
        can_auto = False
        if sit["kind"] == "unused":
            can_auto = config.PROACTIVE_AUTO_SEND and auto_room > 0 and services.is_bound(sit["soldier_id"])
            if not can_auto and room <= 0:
                continue
            item = _propose_unused(sit, taken)
            if item:
                taken.add(item.pop("pick"))
        else:
            item = _propose_shortage(sit)
        if not item:
            skipped += 1
            continue
        aid = services.proactive_add(item)
        if not aid:
            continue
        made += 1
        if can_auto:
            services.proactive_decide(aid, True, by="ai")
            auto_room -= 1
            sent += 1
            log.info("AI 自動發送主動提醒 #%d 給 soldier %s", aid, item["soldier_id"])
        elif item["kind"] == "unused":
            room -= 1  # 留給行政人員確認的「很久沒休」提醒，最多 MAX_UNUSED_PENDING 則
    log.info("AI 主動掃描完成：新增 %d 則（AI 自動發送 %d 則），AI 判斷不需要 %d 則", made, sent, skipped)
    return {"made": made, "sent": sent, "skipped": skipped}
