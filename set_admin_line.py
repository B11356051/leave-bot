"""設定「行政人員專用」LINE 官方帳號的金鑰：只在這個視窗輸入（不會顯示），直接寫進 .env，不經過聊天。"""
import getpass
import re
from pathlib import Path

import httpx

ENV = Path(__file__).resolve().parent / ".env"


def set_line(text: str, key: str, value: str) -> str:
    line = f"{key}={value}"
    pat = re.compile(rf"^{key}=[^\r\n]*", re.M)
    return pat.sub(lambda _: line, text, count=1) if pat.search(text) else text.rstrip("\r\n") + "\n" + line + "\n"


def main() -> None:
    print("=== 設定行政人員專用的 LINE 帳號 ===")
    print("請到 LINE Developers → 行政人員專用的 channel → 複製金鑰。輸入時畫面不會顯示，這是正常的。\n")
    text = ENV.read_text(encoding="utf-8")
    old = dict(re.findall(r"^(ADMIN_LINE_CHANNEL_\w+)=([^\r\n]*)", text, re.M))
    keep = "（已經有存的話直接按 Enter 沿用）" if old.get("ADMIN_LINE_CHANNEL_SECRET") else ""
    secret = getpass.getpass(f"Channel secret（Basic settings 頁）{keep}：").strip() or old.get("ADMIN_LINE_CHANNEL_SECRET", "")
    keep = "（已經有存的話直接按 Enter 沿用）" if old.get("ADMIN_LINE_CHANNEL_ACCESS_TOKEN") else ""
    token = (getpass.getpass(f"Channel access token（Messaging API 頁）{keep}：").strip()
             or old.get("ADMIN_LINE_CHANNEL_ACCESS_TOKEN", ""))
    if not secret or not token:
        print("兩個都要有。")
        raise SystemExit(1)
    if len(secret) != 32 or not re.fullmatch(r"[0-9a-f]+", secret):
        print("Channel secret 應該是 32 個英數字（0-9、a-f），請再確認一次。")
        raise SystemExit(1)
    r = httpx.get("https://api.line.me/v2/bot/info", headers={"Authorization": f"Bearer {token}"}, timeout=10)
    if r.status_code != 200:
        print(f"Channel access token 好像不對（LINE 回應 {r.status_code}），沒有儲存，請再確認一次。")
        raise SystemExit(1)
    info = r.json()
    text = ENV.read_text(encoding="utf-8")
    text = set_line(text, "ADMIN_LINE_CHANNEL_SECRET", secret)
    text = set_line(text, "ADMIN_LINE_CHANNEL_ACCESS_TOKEN", token)
    ENV.write_text(text, encoding="utf-8", newline="")
    print(f"\n已儲存：行政帳號「{info.get('displayName')}」（ID：{info.get('basicId')}）")
    print("別忘了在 LINE Developers 把這個 channel 的 Webhook URL 設成 你的網址/callback/admin，並開啟 Use webhook。")


if __name__ == "__main__":
    main()
