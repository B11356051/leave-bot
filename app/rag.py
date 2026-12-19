"""休假規定知識庫（簡易 RAG）。

把 rules.md 依「## 標題」切成段落，用中文雙字詞（bigram）重疊度找出最相關的段落。
不需要額外的向量資料庫，適合課程展示；之後可以換成向量檢索。
"""
import re
from functools import lru_cache

from .config import RULES_PATH


@lru_cache(maxsize=1)
def _sections() -> list[tuple[str, str]]:
    text = RULES_PATH.read_text(encoding="utf-8")
    parts = re.split(r"^## ", text, flags=re.M)[1:]
    out = []
    for p in parts:
        title, _, body = p.partition("\n")
        out.append((title.strip(), body.strip()))
    return out


def _bigrams(s: str) -> set[str]:
    s = re.sub(r"\s+", "", s)
    return {s[i : i + 2] for i in range(len(s) - 1)}


# 平常的說法 → 規定裡用的詞（「生病了要怎麼請假」要找到「病假」）
_HINTS = (
    (r"生病|看醫生|看病|就醫|發燒|不舒服|住院", "病假"),
    (r"結婚|婚禮|娶|嫁", "婚假"),
    (r"過世|往生|去世|走了|告別式|喪禮|奔喪", "喪假"),
    (r"老婆|太太|配偶|小孩出生|寶寶|生產|生小孩|快生", "陪產假"),
    (r"多久前|多久之前|幾天前|多早|提前|來不來得及|期限", "申請期限"),
    (r"收假|返營|回營|回來|幾點回|歸營", "休假與返營提醒 收假時間"),
    (r"放假時間|幾點放|幾點開始|幾點可以走", "休假與返營提醒 放假時間"),
    (r"代理|交接|交代", "工作交接與代理"),
    (r"換假|換休|互換|交換", "換休"),
    (r"取消|不休了|不想休", "取消申請"),
    (r"颱風|停休|召回|突發", "颱風與突發狀況"),
    (r"人力|留守|人太少|人不夠", "留守人力與排休原則"),
    (r"狀態|進度|草稿|退回|補件|核准|駁回", "申請狀態說明"),
    (r"怎麼請|怎麼申請|流程|步驟|如何申請", "申請流程"),
    (r"出國|國外|日本|韓國|泰國|旅遊|出境", "休假出國"),
)


def _expand(query: str) -> str:
    return query + " " + " ".join(extra for pat, extra in _HINTS if re.search(pat, query))


def search_rules(query: str, top_k: int = 3) -> list[dict]:
    q = _bigrams(_expand(query))
    # 說到某種假的狀況（生病、結婚、過世、生產）或直接說了假別：那一段一定排第一
    strong = {extra for pat, extra in _HINTS[:4] if re.search(pat, query)}
    strong |= {t for t, _ in _sections() if t.endswith("假") and t in query}
    scored = []
    for order, (title, body) in enumerate(_sections()):
        title_hit = len(q & _bigrams(title)) * 3
        body_hit = len(q & _bigrams(body))
        score = title_hit + body_hit + (100 if title in strong else 0)
        if score > 0:
            scored.append((score, -order, title, body))
    scored.sort(reverse=True)  # 分數一樣時，排在前面的段落優先（不再依標題字碼排序）
    return [{"標題": t, "內容": b} for _, _, t, b in scored[:top_k]]
