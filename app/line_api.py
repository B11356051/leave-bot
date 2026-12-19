"""LINE Messaging API：驗證 Webhook 簽章、回覆與推播訊息。

有兩個官方帳號：
- 官兵用的「排休小助理」（admin=False）：請假、查假期、回報交接、返營。
- 行政人員專用的帳號（admin=True）：推播待辦、按按鈕決定（恢復休假、確認返營）。
  還沒設定行政人員帳號時，行政推播改用官兵的帳號發送。
"""
import base64
import hashlib
import hmac
import logging

import httpx

from . import config

log = logging.getLogger("line")
API = "https://api.line.me/v2/bot"


def _creds(admin: bool) -> tuple[str, str, bool]:
    if admin and config.ADMIN_LINE_ENABLED:
        return config.ADMIN_LINE_CHANNEL_SECRET, config.ADMIN_LINE_CHANNEL_ACCESS_TOKEN, True
    if admin:
        return "", "", False
    return config.LINE_CHANNEL_SECRET, config.LINE_CHANNEL_ACCESS_TOKEN, config.LINE_ENABLED


def _channel(admin: bool) -> bool:
    """行政推播：有行政人員帳號就用它，沒有就退回官兵的帳號。"""
    return admin and config.ADMIN_LINE_ENABLED


def verify_signature(body: bytes, signature: str, admin: bool = False) -> bool:
    secret, _, _ = _creds(admin)
    if not secret:
        return False
    digest = hmac.new(secret.encode(), body, hashlib.sha256).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature or "")


def _headers(admin: bool = False) -> dict:
    return {"Authorization": f"Bearer {_creds(_channel(admin))[1]}"}


def _enabled(admin: bool = False) -> bool:
    return _creds(_channel(admin))[2]


def _messages(text: str, quick: list[tuple[str, str]] | None = None) -> list[dict]:
    # LINE 單則訊息上限 5000 字；quick：訊息下方的快速按鈕（標籤, 按下後送出的文字），最多 13 個
    msg = {"type": "text", "text": text[:4900]}
    if quick:
        msg["quickReply"] = {"items": [{"type": "action", "action": {"type": "message", "label": label[:20], "text": t}}
                                       for label, t in quick[:13]]}
    return [msg]


def reply(reply_token: str, text: str | list[str], admin: bool = False,
          quick: list[tuple[str, str]] | None = None) -> bool:
    """text 可以是一則，或一串（依序變成好幾則訊息，LINE 一次最多 5 則；快速按鈕放在最後一則）。"""
    if not _enabled(admin):
        return False
    texts = [text] if isinstance(text, str) else list(text)[:5]
    messages = [m for i, t in enumerate(texts) for m in _messages(t, quick if i == len(texts) - 1 else None)]
    r = httpx.post(f"{API}/message/reply", headers=_headers(admin), timeout=10,
                   json={"replyToken": reply_token, "messages": messages})
    if r.status_code != 200:
        log.warning("LINE reply 失敗 %s %s", r.status_code, r.text)
    return r.status_code == 200


def push(user_id: str, text: str, quick: list[tuple[str, str]] | None = None, admin: bool = False) -> bool:
    if not _enabled(admin):
        log.info("[未設定 LINE，略過推播] %s: %s", user_id, text)
        return False
    r = httpx.post(f"{API}/message/push", headers=_headers(admin), timeout=10,
                   json={"to": user_id, "messages": _messages(text, quick)})
    if r.status_code != 200:
        log.warning("LINE push 失敗 %s %s", r.status_code, r.text)
    return r.status_code == 200


_BOT_ID: dict[bool, str] = {}


def bot_basic_id(admin: bool = False) -> str | None:
    """官方帳號的 LINE ID（例如 @403kmxyh），用來產生加好友的 QR Code。
    admin=True 只看行政人員專用帳號，還沒設定就回傳 None（不會拿官兵的帳號代替）。"""
    secret, token, enabled = _creds(admin)
    if not enabled:
        return None
    if admin not in _BOT_ID:
        try:
            r = httpx.get(f"{API}/info", headers={"Authorization": f"Bearer {token}"}, timeout=10)
            if r.status_code == 200 and r.json().get("basicId"):
                _BOT_ID[admin] = r.json()["basicId"]
        except httpx.HTTPError:
            pass
    return _BOT_ID.get(admin)


def show_loading(user_id: str, seconds: int = 20, admin: bool = False) -> None:
    """在聊天室顯示「輸入中」動畫，讓使用者知道 AI 正在處理。"""
    if not _enabled(admin):
        return
    try:
        httpx.post(f"{API}/chat/loading/start", headers=_headers(admin), timeout=5,
                   json={"chatId": user_id, "loadingSeconds": seconds})
    except httpx.HTTPError:
        pass
