"""CLI utilities for the same SQLite database used by main.py.

Examples:
  python admin.py users
  python admin.py find +79990000000
  python admin.py send +79990000000 "Здравствуйте!"
  python admin.py selected +79990000000,+79991112233 "Сообщение"
  python admin.py broadcast "Сообщение всем активным"
  python admin.py export
"""
import argparse
import os
import sqlite3
import sys
import time
import requests

API_BASE = "https://platform-api2.max.ru"
TOKEN = os.getenv("MAX_TOKEN", "").strip()
DB_PATH = os.getenv("DATABASE_PATH", "users.sqlite3")

def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con

def normalize_phone(value):
    digits = "".join(ch for ch in value if ch.isdigit())
    if not 10 <= len(digits) <= 15:
        raise ValueError(f"Некорректный номер: {value}")
    return "+" + digits

def send(user_id, text):
    if not TOKEN:
        raise RuntimeError("Сначала задайте MAX_TOKEN в переменных окружения.")
    r = requests.post(
        f"{API_BASE}/messages",
        headers={"Authorization": TOKEN, "Content-Type": "application/json"},
        params={"user_id": str(user_id)},
        json={"text": text},
        timeout=25,
    )
    if not r.ok:
        raise RuntimeError(f"MAX API HTTP {r.status_code}: {r.text[:300]}")
    return True

def main():
    parser = argparse.ArgumentParser(description="MAX bot admin CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("users")
    p = sub.add_parser("find"); p.add_argument("phone")
    p = sub.add_parser("send"); p.add_argument("phone"); p.add_argument("text")
    p = sub.add_parser("selected"); p.add_argument("phones"); p.add_argument("text")
    p = sub.add_parser("broadcast"); p.add_argument("text")
    sub.add_parser("export")
    args = parser.parse_args()

    with db() as con:
        if args.command == "users":
            print("Всего:", con.execute("SELECT COUNT(*) FROM users").fetchone()[0])
            print("Активных:", con.execute("SELECT COUNT(*) FROM users WHERE active=1").fetchone()[0])
            print("С телефоном:", con.execute("SELECT COUNT(*) FROM users WHERE phone IS NOT NULL").fetchone()[0])
        elif args.command == "find":
            phone = normalize_phone(args.phone)
            rows = con.execute("SELECT * FROM users WHERE phone=? ORDER BY updated_at DESC", (phone,)).fetchall()
            for r in rows:
                print(dict(r))
            if not rows: print("Пользователь не найден.")
        elif args.command == "export":
            rows = con.execute("SELECT phone, first_name, last_name, user_id, active, phone_verified FROM users ORDER BY started_at DESC").fetchall()
            print("phone\tfirst_name\tlast_name\tuser_id\tactive\tphone_verified")
            for r in rows:
                print("\t".join(str(r[k] if r[k] is not None else "") for k in ("phone","first_name","last_name","user_id","active","phone_verified")))
        elif args.command == "send":
            phone = normalize_phone(args.phone)
            row = con.execute("SELECT user_id, active FROM users WHERE phone=? ORDER BY updated_at DESC LIMIT 1", (phone,)).fetchone()
            if not row: raise SystemExit("Пользователь не найден.")
            if not row["active"]: raise SystemExit("Пользователь остановил бота.")
            send(row["user_id"], args.text)
            print("Сообщение отправлено.")
        elif args.command == "selected":
            phones = list(dict.fromkeys(normalize_phone(p) for p in args.phones.split(",") if p.strip()))
            if not phones: raise SystemExit("Список номеров пуст.")
            marks = ",".join("?" for _ in phones)
            rows = con.execute(f"SELECT user_id, phone FROM users WHERE active=1 AND phone IN ({marks})", phones).fetchall()
            sent = failed = 0
            for row in rows:
                try:
                    send(row["user_id"], args.text); sent += 1
                except Exception as e:
                    print(f"Ошибка {row['phone']}: {e}", file=sys.stderr); failed += 1
                time.sleep(0.55)
            print(f"Найдено: {len(rows)}; отправлено: {sent}; ошибок: {failed}")
        elif args.command == "broadcast":
            rows = con.execute("SELECT user_id FROM users WHERE active=1").fetchall()
            sent = failed = 0
            for row in rows:
                try: send(row["user_id"], args.text); sent += 1
                except Exception as e:
                    print(f"Ошибка для MAX ID {row['user_id']}: {e}", file=sys.stderr); failed += 1
                time.sleep(0.55)
            print(f"Активных: {len(rows)}; отправлено: {sent}; ошибок: {failed}")

if __name__ == "__main__":
    main()
