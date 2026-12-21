"""Команды администратора через MAX API.
Можно запускать в консоли Bothost: python admin.py
Основное управление также доступно в личном чате с ботом по командам /stats, /find, /send, /broadcast.
"""
import os
import sys
import requests
import certifi
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TOKEN = os.getenv("MAX_TOKEN", "").strip()
CA_BUNDLE = BASE_DIR / "combined-ca-bundle.pem"
if not CA_BUNDLE.exists():
    print("Сначала запустите main.py, чтобы создать combined-ca-bundle.pem")
    raise SystemExit(1)
if not TOKEN:
    print("Не задан MAX_TOKEN в переменных окружения Bothost")
    raise SystemExit(1)

def send(user_id, text):
    r = requests.post(
        "https://platform-api2.max.ru/messages",
        params={"user_id": str(user_id)},
        headers={"Authorization": TOKEN, "Content-Type": "application/json"},
        json={"text": text}, timeout=30, verify=str(CA_BUNDLE)
    )
    print("HTTP", r.status_code, r.text[:1000])
    r.raise_for_status()

if len(sys.argv) < 3:
    print('Использование: python admin.py USER_ID "Текст сообщения"')
else:
    send(sys.argv[1], " ".join(sys.argv[2:]))
