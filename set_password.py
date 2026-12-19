"""更改（或忘記時重設）行政人員的後台密碼：密碼只在這個視窗輸入（不會顯示），直接存進資料庫（只存雜湊），
不經過任何聊天或網路。同時換一組新的 SECRET_KEY，讓所有已登入的後台都要重新登入。"""
import getpass
import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".env"
sys.path.insert(0, str(ROOT))


def set_line(text: str, key: str, value: str) -> str:
    line = f"{key}={value}"
    pat = re.compile(rf"^{key}=[^\r\n]*", re.M)
    return pat.sub(lambda _: line, text, count=1) if pat.search(text) else text.rstrip("\r\n") + "\n" + line + "\n"


def main() -> None:
    from app import auth, db
    db.init_db()
    conn = db.connect()
    names = [r["name"] for r in conn.execute("SELECT name FROM admins WHERE active=1 ORDER BY id")]
    print("=== 更改排休小助理後台密碼 ===")
    print("目前的行政人員：" + "、".join(names))
    name = input(f"要改誰的密碼？（直接按 Enter 就是 {names[0]}）：").strip() or names[0]
    if name not in names:
        print(f"找不到行政人員「{name}」。")
        sys.exit(1)
    print("\n輸入時畫面不會顯示任何字，這是正常的。至少 8 個字。\n")
    while True:
        pw = getpass.getpass("新密碼：")
        if len(pw) < 8:
            print("密碼要至少 8 個字，請重新輸入。\n")
            continue
        if getpass.getpass("再輸入一次：") != pw:
            print("兩次輸入不一樣，請重新輸入。\n")
            continue
        break
    conn.execute("UPDATE admins SET pw_hash=? WHERE name=?", (auth.hash_password(pw), name))
    conn.close()
    text = ENV.read_text(encoding="utf-8")
    ENV.write_text(set_line(text, "SECRET_KEY", secrets.token_hex(32)), encoding="utf-8", newline="")
    print(f"\n「{name}」的密碼已更新。")


if __name__ == "__main__":
    main()
