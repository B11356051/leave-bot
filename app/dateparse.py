"""把中文日期說法換算成日期（程式算，不靠 AI，所以不會算錯）。

支援：今天/明天/後天/大後天、週五/這週五/下週五/下下週五（週、禮拜、星期都可以）、
12/25、12月25日、25號、2026-12-25，以及「到」「至」「~」表示範圍、「休兩天」「3天」表示天數。
"""
import re
from datetime import date, timedelta

CN_NUM = {"一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

# 手機輸入法常打出全形的數字和符號（１２／１７、12／16～12／17）：先換成半形再判斷
_FULLWIDTH = str.maketrans({**{chr(0xFF10 + i): str(i) for i in range(10)},
                            "／": "/", "～": "~", "〜": "~", "－": "-", "—": "-", "–": "-", "．": ".", "：": ":", "　": " "})


def normalize(text: str) -> str:
    return (text or "").translate(_FULLWIDTH)


_REL = {"今天": 0, "明天": 1, "後天": 2, "大後天": 3}
_PATTERN = re.compile(
    r"(?P<iso>\d{4}-\d{1,2}-\d{1,2})"
    r"|(?P<md>\d{1,2})\s*[/月]\s*(?P<d>\d{1,2})\s*[日號]?"
    r"|(?P<week>(?:下下|下|這|本)?(?:週|周|禮拜|星期))(?P<wd>[一二三四五六日天])"
    r"|(?P<rel>大後天|後天|明天|今天)"
    r"|(?P<day>\d{1,2})\s*[號日]"
)
_DURATION = re.compile(r"(?:休|請|共|連休)?\s*(?P<n>\d+|[一二兩三四五六七八九十])\s*天")
_RANGE_WORD = re.compile(r"到|至|~|～|－|-")
_LIST_WORD = re.compile(r"^\s*(、|,|，|跟|和|及|與)\s*$")  # 「12/30、12/31」「12/30 跟 12/31」
# 節日說法 → 國定假日表（db.HOLIDAYS）裡的名稱
_FESTIVALS = ((r"過年|春節|除夕|新年|農曆年", "春節"), (r"清明|兒童節", "清明"), (r"端午", "端午"),
              (r"中秋", "中秋"), (r"國慶|雙十", "國慶"), (r"元旦|跨年", "開國紀念日"),
              (r"聖誕|耶誕|行憲", "行憲紀念日"), (r"勞動節|五一", "勞動節"), (r"228|和平紀念", "和平紀念日"))


def _to_int(s: str) -> int:
    return int(s) if s.isdigit() else CN_NUM.get(s, 0)


def _resolve(m: re.Match, today: date) -> date | None:
    try:
        if m.group("iso"):
            return date.fromisoformat("-".join(f"{int(x):02d}" if i else x for i, x in enumerate(m.group("iso").split("-"))))
        if m.group("md"):
            d = date(today.year, int(m.group("md")), int(m.group("d")))
            return d if d >= today - timedelta(days=30) else d.replace(year=today.year + 1)
        if m.group("week"):
            prefix = m.group("week")
            target = WEEKDAY[m.group("wd")]
            monday = today - timedelta(days=today.weekday())
            weeks = 2 if prefix.startswith("下下") else 1 if prefix.startswith("下") else 0
            d = monday + timedelta(weeks=weeks, days=target)
            if weeks == 0 and d < today:  # 「週一」但今天已經過了 → 下週一
                d += timedelta(weeks=1)
            return d
        if m.group("rel"):
            return today + timedelta(days=_REL[m.group("rel")])
        if m.group("day"):
            d = int(m.group("day"))
            y, mo = today.year, today.month
            if d < today.day:
                mo += 1
                if mo > 12:
                    y, mo = y + 1, 1
            return date(y, mo, d)
    except ValueError:
        return None
    return None


def parse_dates(text: str, today: date | None = None) -> tuple[str, str] | None:
    """回傳 (開始, 結束) 的 YYYY-MM-DD；找不到日期回傳 None。"""
    text = normalize(text)
    today = today or date.today()
    matches = list(_PATTERN.finditer(text))
    found = [(m, _resolve(m, today)) for m in matches]
    found = [(m, d) for m, d in found if d]
    if not found:
        return None
    start = found[0][1]
    end = start
    between = text[found[0][0].end():found[1][0].start()] if len(found) >= 2 else None
    if between is not None and (_RANGE_WORD.search(between) or not between.strip() or _LIST_WORD.match(between)):
        end = found[-1][1] if _LIST_WORD.match(between) else found[1][1]
    else:
        dur = _DURATION.search(text)
        if dur and _to_int(dur.group("n")) > 1:
            end = start + timedelta(days=_to_int(dur.group("n")) - 1)
    if end < start:
        start, end = end, start
    return start.isoformat(), end.isoformat()


def parse_days(text: str) -> int:
    """「休三天」「3天」→ 3；沒提到回傳 0。"""
    text = normalize(text)
    m = _DURATION.search(text)
    return _to_int(m.group("n")) if m else 0


def parse_period(text: str, today: date | None = None) -> tuple[str, str] | None:
    """「下個月」「這個月」「1月」「過年」等期間說法 → (開始, 結束)。"""
    text = normalize(text)
    today = today or date.today()

    def month_range(y: int, m: int):
        first = date(y, m, 1)
        last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1))
        return max(first, today).isoformat(), last.isoformat()

    for pat, name in _FESTIVALS:  # 「過年想回家」：找下一個春節連假，前後各多看 3 天
        if re.search(pat, text):
            from .db import HOLIDAYS
            days = sorted(d for d, n in HOLIDAYS if name in n and d >= today.isoformat())
            if days:
                s = max(date.fromisoformat(days[0]) - timedelta(days=3), today)
                run = [days[0]]
                for d in days[1:]:  # 只取第一段連續的假日
                    if (date.fromisoformat(d) - date.fromisoformat(run[-1])).days > 1:
                        break
                    run.append(d)
                return s.isoformat(), (date.fromisoformat(run[-1]) + timedelta(days=3)).isoformat()
    if "下個月" in text or "下月" in text:
        y, m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        return month_range(y, m)
    if "這個月" in text or "本月" in text:
        return month_range(today.year, today.month)
    if re.search(r"下週|下禮拜|下星期", text) and not re.search(r"(下週|下禮拜|下星期)[一二三四五六日天]", text):
        monday = today - timedelta(days=today.weekday()) + timedelta(weeks=1)
        return monday.isoformat(), (monday + timedelta(days=6)).isoformat()
    m = re.search(r"(\d{1,2})\s*月(?!\s*\d)", text)
    if m and 1 <= int(m.group(1)) <= 12:
        mo = int(m.group(1))
        y = today.year + (1 if mo < today.month else 0)
        return month_range(y, mo)
    return None


def parse_leave_type(text: str) -> str:
    for t in ("榮譽假", "慰勞假", "事假", "病假", "婚假", "喪假", "陪產假"):
        if t in text or t[:2] in text:
            return t
    if re.search(r"結婚|婚禮", text):
        return "婚假"
    if re.search(r"過世|往生|告別式|喪禮", text):
        return "喪假"
    if re.search(r"太太生|老婆生|小孩出生|寶寶出生|陪產", text):
        return "陪產假"
    if re.search(r"生病|看醫生|看病|就醫|發燒|不舒服", text):
        return "病假"
    if re.search(r"私事|家裡有事|辦事", text):
        return "事假"
    return ""


# 「那就幫我申請」「好」這類說法，表示要沿用前面對話提到的假別和日期
WEEKEND = re.compile(r"週末|周末|假日|連假|禮拜六|星期六|週六|周六|禮拜天|星期天|星期日|週日|周日")


def wants_weekend(text: str) -> bool:
    return bool(WEEKEND.search(text))


# ---------- AI 文字的星期檢查（小模型常把星期幾、週末寫錯） ----------
_WD = "一二三四五六日"
_LABELED = re.compile(
    r"(?:(?P<y>\d{4})-)?(?P<m>\d{1,2})\s*[-/月]\s*(?P<d>\d{1,2})\s*[日號]?\s*"
    r"(?:[（(]\s*(?:週|周|星期|禮拜)?(?P<w>[一二三四五六日天])(?:[・、,，][^）)]{0,12})?\s*[）)]|(?:週|周|星期|禮拜)(?P<w2>[一二三四五六日天]))")
_ISO = re.compile(r"\d{4}-\d{1,2}-\d{1,2}")
_ANY_WEEKEND = re.compile(r"週末|周末|(?:週|周|星期|禮拜)六日")
_REST = re.compile(r"假日|連假")
_SAT = re.compile(r"(?:週|周|星期|禮拜)六")
_SUN = re.compile(r"(?:週|周|星期|禮拜)[日天]")


def dates_in(text: str) -> list[date]:
    """文字裡所有 YYYY-MM-DD 日期（給檢查用）。"""
    text = normalize(text)
    out = []
    for m in _ISO.finditer(text or ""):
        try:
            out.append(date.fromisoformat("-".join(f"{int(x):02d}" for x in m.group().split("-"))))
        except ValueError:
            pass
    return out


def _label_date(m, known: list[date], today: date) -> date | None:
    mo, d = int(m.group("m")), int(m.group("d"))
    try:
        if m.group("y"):
            return date(int(m.group("y")), mo, d)
        for k in known:
            if (k.month, k.day) == (mo, d):
                return k
        x = date(today.year, mo, d)
        return x if x >= today - timedelta(days=60) else date(today.year + 1, mo, d)
    except ValueError:
        return None


def weekday_problems(text: str, days: list[date], today: date | None = None, holidays=()) -> list[str]:
    """檢查 AI 寫的星期：
    1. 日期後面標的星期幾（例如「12/22（二）」「12/26 週六」）要跟日曆一樣。
    2. 說「週末、假日、週六日」，相關日期裡就要真的有週六或週日；
       說「週六」就要有週六，說「週日」就要有週日；說「假日、連假」，要有週末或國定假日。"""
    text = normalize(text)
    today = today or date.today()
    text = text or ""
    problems = []
    for m in _LABELED.finditer(text):
        real = _label_date(m, days, today)
        said = (m.group("w") or m.group("w2")).replace("天", "日")
        if real and _WD[real.weekday()] != said:
            problems.append(f"{m.group().strip()} 其實是星期{_WD[real.weekday()]}")
    rest = _LABELED.sub("", text)
    wds = {d.weekday() for d in days}
    if _ANY_WEEKEND.search(rest) and not wds & {5, 6}:
        problems.append("說有週末，但日期沒有週六日")
    rest = _ANY_WEEKEND.sub("", rest)
    if _REST.search(rest) and not (wds & {5, 6} or any(d in holidays for d in days)):
        problems.append("說是假日，但日期沒有週末或國定假日")
    rest = _REST.sub("", rest)
    if _SAT.search(rest) and 5 not in wds:
        problems.append("說有週六，但日期沒有週六")
    if _SUN.search(rest) and 6 not in wds:
        problems.append("說有週日，但日期沒有週日")
    return problems


REFERS_BACK = re.compile(r"那就|那天|這天|同一天|剛剛|剛才|上面|那幾天|這幾天|^好|^對|^可以|^ok", re.I)
