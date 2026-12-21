import hashlib
import hmac
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
from flask import Flask, request, jsonify

API_BASE = "https://platform-api2.max.ru"
BOT_TOKEN = os.getenv("MAX_TOKEN", "").strip()
ADMIN_IDS = {
    x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()
}
DATABASE_PATH = os.getenv("DATABASE_PATH", "users.sqlite3")
ANKETA_URL = os.getenv("ANKETA_URL", "https://clck.ru/3Xmyex").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
PORT = int(os.getenv("PORT", "8080"))

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("max-bot")
app = Flask(__name__)

FIRST_MESSAGE = "Здравствуйте!\nПришлите свой номер телефона."
SECOND_MESSAGE = (
    "Отлично, вижу ваш отклик!\n"
    "- Вы можете выбрать любое время для работы, так как весь процесс проходит через наше приложение.\n"
    "- Можно использовать в качестве подработки на пару часов в день, либо работать полный день.\n"
    "- Выплаты происходят ежедневно, оплату за каждый заказ вы также видите в приложении.\n"
    "- Для сотрудников скидки на заказ еды, аренду самокатов и много других бонусов.\n"
    "- Район выбираете сами, можно стартовать сразу из дома\n"
    "- Анкета на все вакансии одна. В офисе можете озвучить предпочтение к вакансии.\n\n"
    "Заполните анкету по ссылке ниже, а затем приходите к нам!\n"
    "Ваша ссылка для заполнения анкеты:"
)

def db():
    conn = sqlite3.connect(DATABASE_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                chat_id TEXT,
                first_name TEXT,
                last_name TEXT,
                username TEXT,
                phone TEXT,
                phone_verified INTEGER NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                application_sent INTEGER NOT NULL DEFAULT 0
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_users_phone ON users(phone)")
        con.execute("""
            CREATE TABLE IF NOT EXISTS processed_updates (
                update_key TEXT PRIMARY KEY,
                processed_at TEXT NOT NULL
            )
        """)

def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def api_request(method, path, *, params=None, payload=None):
    if not BOT_TOKEN:
        raise RuntimeError("MAX_TOKEN не задан в переменных окружения")
    response = requests.request(
        method,
        f"{API_BASE}{path}",
        headers={"Authorization": BOT_TOKEN, "Content-Type": "application/json"},
        params=params,
        json=payload,
        timeout=25,
    )
    if not response.ok:
        # Не логируем заголовки и токен.
        log.error("MAX API error %s %s: HTTP %s, body=%s",
                  method, path, response.status_code, response.text[:500])
        response.raise_for_status()
    if response.text:
        try:
            return response.json()
        except ValueError:
            return {"raw": response.text}
    return {}

def send_message(user_id, text, attachments=None):
    body = {"text": text}
    if attachments:
        body["attachments"] = attachments
    return api_request("POST", "/messages", params={"user_id": str(user_id)}, payload=body)

def contact_keyboard():
    return [{
        "type": "inline_keyboard",
        "payload": {
            "buttons": [[
                {"type": "request_contact", "text": "Поделиться номером телефона"}
            ]]
        }
    }]

def application_keyboard():
    return [{
        "type": "inline_keyboard",
        "payload": {
            "buttons": [[
                {"type": "link", "text": "Заполнить анкету", "url": ANKETA_URL}
            ]]
        }
    }]

def upsert_user(user_id, chat_id=None, user=None, active=1):
    user = user or {}
    stamp = now_iso()
    with db() as con:
        con.execute("""
            INSERT INTO users
                (user_id, chat_id, first_name, last_name, username, started_at, updated_at, active)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                chat_id=COALESCE(excluded.chat_id, users.chat_id),
                first_name=COALESCE(excluded.first_name, users.first_name),
                last_name=COALESCE(excluded.last_name, users.last_name),
                username=COALESCE(excluded.username, users.username),
                updated_at=excluded.updated_at,
                active=excluded.active
        """, (
            str(user_id), str(chat_id) if chat_id is not None else None,
            user.get("first_name"), user.get("last_name"), user.get("username"),
            stamp, stamp, active
        ))

def save_phone(user_id, phone, verified):
    normalized = normalize_phone(phone)
    if not normalized:
        return False
    with db() as con:
        con.execute("""
            UPDATE users SET phone=?, phone_verified=?, updated_at=?
            WHERE user_id=?
        """, (normalized, int(bool(verified)), now_iso(), str(user_id)))
    return True

def normalize_phone(value):
    if not value:
        return None
    digits = re.sub(r"\D", "", str(value))
    if len(digits) < 10 or len(digits) > 15:
        return None
    return "+" + digits

def contact_phone(payload):
    """Extract phone and the contact fields from the MAX contact attachment."""
    payload = payload or {}
    vcf = (payload.get("vcf_info") or "").replace("\\r\\n", "\r\n")
    phone = None
    # Prefer TEL in vCard; fallback to common max_info structures.
    match = re.search(r"(?im)^TEL[^:]*:([^\r\n]+)", vcf)
    if match:
        phone = match.group(1).strip()
    if not phone:
        info = payload.get("max_info") or {}
        for key in ("phone", "phone_number", "tel"):
            if info.get(key):
                phone = info[key]
                break
    return phone, vcf, payload.get("hash")

def verify_contact_hash(vcf_info, supplied_hash):
    if not BOT_TOKEN or not vcf_info or not supplied_hash:
        return False
    # MAX documentation: HMAC-SHA256(access_token, vcf_info).
    expected = hmac.new(
        BOT_TOKEN.encode("utf-8"),
        vcf_info.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, str(supplied_hash))

def get_message(update):
    return update.get("message") or update.get("body") or {}

def get_sender(message, update):
    sender = message.get("sender") or update.get("user") or {}
    return sender

def update_key(update):
    # MAX updates may not expose a universal event ID in all payload variants.
    # A stable digest prevents accidental duplicate handling where payload repeats.
    raw = json_dumps(update)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

def json_dumps(value):
    import json
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

def already_processed(key):
    with db() as con:
        return con.execute("SELECT 1 FROM processed_updates WHERE update_key=?", (key,)).fetchone() is not None

def mark_processed(key):
    with db() as con:
        con.execute("INSERT OR IGNORE INTO processed_updates(update_key, processed_at) VALUES (?, ?)",
                    (key, now_iso()))

def is_admin(user_id):
    return str(user_id) in ADMIN_IDS

def send_admin_help(user_id):
    text = (
        "Команды администратора:\n"
        "/find +79990000000 — найти пользователя по номеру\n"
        "/users — количество пользователей\n"
        "/send +79990000000 Текст сообщения — написать одному\n"
        "/send_selected +79990000000,+79991112233 Текст — написать выбранным\n"
        "/broadcast Текст сообщения — отправить активной базе\n"
        "/export — получить список пользователей в текстовом виде\n\n"
        "В рассылку входят пользователи, которые запускали бота и не остановили его."
    )
    send_message(user_id, text)

def admin_command(user_id, text):
    if not is_admin(user_id):
        return False
    text = text.strip()
    if text in ("/admin", "/help"):
        send_admin_help(user_id)
        return True
    if text == "/users":
        with db() as con:
            total = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            active = con.execute("SELECT COUNT(*) FROM users WHERE active=1").fetchone()[0]
            phones = con.execute("SELECT COUNT(*) FROM users WHERE phone IS NOT NULL").fetchone()[0]
        send_message(user_id, f"Всего: {total}\nАктивных: {active}\nС номером: {phones}")
        return True
    if text.startswith("/find "):
        phone = normalize_phone(text.split(maxsplit=1)[1])
        if not phone:
            send_message(user_id, "Не распознал номер. Пример: /find +79990000000")
            return True
        with db() as con:
            rows = con.execute("SELECT * FROM users WHERE phone=? ORDER BY updated_at DESC", (phone,)).fetchall()
        if not rows:
            send_message(user_id, "Пользователь с таким номером не найден.")
        else:
            lines = []
            for r in rows[:20]:
                lines.append(
                    f"Имя: {r['first_name'] or ''} {r['last_name'] or ''}\n"
                    f"Телефон: {r['phone']}\nMAX user_id: {r['user_id']}\n"
                    f"Активен: {'да' if r['active'] else 'нет'}\n"
                    f"Проверен MAX: {'да' if r['phone_verified'] else 'нет'}"
                )
            send_message(user_id, "\n\n".join(lines))
        return True
    if text.startswith("/send_selected "):
        rest = text[len("/send_selected "):]
        split = rest.split(maxsplit=1)
        if len(split) != 2:
            send_message(user_id, "Формат: /send_selected +79990000000,+79991112233 Текст")
            return True
        phone_list, message = split[0], split[1]
        phones = [normalize_phone(p) for p in phone_list.split(",")]
        phones = list(dict.fromkeys(p for p in phones if p))
        if not phones:
            send_message(user_id, "Не распознал номера.")
            return True
        with db() as con:
            placeholders = ",".join("?" for _ in phones)
            rows = con.execute(
                f"SELECT user_id, phone FROM users WHERE active=1 AND phone IN ({placeholders})",
                phones
            ).fetchall()
        sent, failed = 0, 0
        for row in rows:
            try:
                send_message(row["user_id"], message)
                sent += 1
                time.sleep(0.55)
            except Exception:
                failed += 1
        send_message(user_id, f"Выбрано номеров: {len(phones)}\nНайдено активных: {len(rows)}\nОтправлено: {sent}\nОшибок: {failed}")
        return True
    if text.startswith("/send "):
        rest = text[len("/send "):]
        split = rest.split(maxsplit=1)
        if len(split) != 2:
            send_message(user_id, "Формат: /send +79990000000 Текст сообщения")
            return True
        phone = normalize_phone(split[0])
        message = split[1]
        if not phone:
            send_message(user_id, "Не распознал номер.")
            return True
        with db() as con:
            row = con.execute("SELECT user_id, active FROM users WHERE phone=? ORDER BY updated_at DESC LIMIT 1", (phone,)).fetchone()
        if not row:
            send_message(user_id, "Пользователь не найден.")
        elif not row["active"]:
            send_message(user_id, "Пользователь остановил бота; сообщение не отправлено.")
        else:
            try:
                send_message(row["user_id"], message)
                send_message(user_id, "Сообщение отправлено.")
            except Exception as exc:
                log.warning("Admin direct send failed: %s", exc)
                send_message(user_id, "Не удалось отправить. Проверьте логи Bothost.")
        return True
    if text.startswith("/broadcast "):
        message = text[len("/broadcast "):].strip()
        if not message:
            send_message(user_id, "После команды укажите текст.")
            return True
        with db() as con:
            rows = con.execute("SELECT user_id FROM users WHERE active=1").fetchall()
        sent, failed = 0, 0
        for row in rows:
            try:
                send_message(row["user_id"], message)
                sent += 1
            except Exception as exc:
                failed += 1
                log.warning("Broadcast failed for user_id=%s: %s", row["user_id"], exc)
            time.sleep(0.55)  # API rate limit: max 2 messages/sec per dialog.
        send_message(user_id, f"Рассылка завершена.\nВсего активных: {len(rows)}\nОтправлено: {sent}\nОшибок: {failed}")
        return True
    if text == "/export":
        with db() as con:
            rows = con.execute(
                "SELECT phone, first_name, last_name, user_id, active, phone_verified FROM users ORDER BY started_at DESC LIMIT 100"
            ).fetchall()
        if not rows:
            send_message(user_id, "База пока пустая.")
        else:
            lines = ["Телефон | Имя | MAX ID | Активен | Номер подтверждён"]
            for r in rows:
                lines.append(
                    f"{r['phone'] or '—'} | {(r['first_name'] or '')} {(r['last_name'] or '')} | "
                    f"{r['user_id']} | {r['active']} | {r['phone_verified']}"
                )
            # Keep within MAX message length.
            for i in range(0, len(lines), 25):
                send_message(user_id, "\n".join(lines[i:i+25])[:3900])
        return True
    return False

def process_update(update):
    utype = update.get("update_type", "")
    message = get_message(update)
    sender = get_sender(message, update)
    user_id = sender.get("user_id") or update.get("user_id")
    chat_id = message.get("recipient", {}).get("chat_id") or message.get("chat_id") or update.get("chat_id")

    if utype == "bot_stopped":
        stopped_user = update.get("user") or sender
        stopped_id = stopped_user.get("user_id")
        if stopped_id is not None:
            upsert_user(stopped_id, update.get("chat_id"), stopped_user, active=0)
        return

    if utype == "bot_started":
        started_user = update.get("user") or sender
        started_id = started_user.get("user_id")
        if started_id is not None:
            upsert_user(started_id, update.get("chat_id"), started_user, active=1)
            send_message(started_id, FIRST_MESSAGE, contact_keyboard())
        return

    if utype != "message_created" or user_id is None:
        return

    upsert_user(user_id, chat_id, sender, active=1)
    body = message.get("body") or {}
    if isinstance(body, dict):
        text = (body.get("text") or message.get("text") or "").strip()
        attachments = body.get("attachments") or message.get("attachments") or []
    else:
        text = (str(body) or message.get("text") or "").strip()
        attachments = message.get("attachments") or []

    if text.lower() == "/myid":
        send_message(user_id, f"Ваш MAX user_id: {user_id}")
        return

    if is_admin(user_id) and text.startswith("/"):
        if admin_command(user_id, text):
            return

    if text.lower() in ("/start", "старт", "начать"):
        send_message(user_id, FIRST_MESSAGE, contact_keyboard())
        return

    contact = next((a for a in attachments if a.get("type") == "contact"), None)
    if contact:
        payload = contact.get("payload") or {}
        phone, vcf_info, supplied_hash = contact_phone(payload)
        verified = verify_contact_hash(vcf_info, supplied_hash)
        if not phone:
            send_message(user_id, "Не удалось прочитать номер из контакта. Нажмите кнопку ниже и отправьте контакт ещё раз.", contact_keyboard())
            return
        if not save_phone(user_id, phone, verified):
            send_message(user_id, "Не удалось распознать номер телефона. Попробуйте отправить контакт ещё раз.", contact_keyboard())
            return
        # The number is saved and associated with MAX user_id; send the application link.
        send_message(user_id, SECOND_MESSAGE, application_keyboard())
        with db() as con:
            con.execute("UPDATE users SET application_sent=1, updated_at=? WHERE user_id=?", (now_iso(), str(user_id)))
        return

    # A manual phone number is deliberately not treated as verified registration.
    if text and re.search(r"\+?\d[\d\s()\-]{8,}", text):
        send_message(user_id, "Чтобы подтвердить номер, нажмите кнопку «Поделиться номером телефона» ниже.", contact_keyboard())
        return

@app.get("/")
def health():
    return jsonify({"status": "ok", "service": "MAX recruitment bot"})

@app.post("/webhook")
def webhook():
    if WEBHOOK_SECRET:
        supplied = request.headers.get("X-Max-Bot-Api-Secret", "")
        if not hmac.compare_digest(supplied, WEBHOOK_SECRET):
            return jsonify({"error": "unauthorized"}), 401
    update = request.get_json(silent=True) or {}
    try:
        key = update_key(update)
        if already_processed(key):
            return jsonify({"ok": True, "duplicate": True})
        process_update(update)
        mark_processed(key)
        return jsonify({"ok": True})
    except Exception as exc:
        log.exception("Failed to process webhook update")
        # Return 500 so MAX can retry if supported by its delivery mechanism.
        return jsonify({"error": "processing_failed"}), 500

if __name__ == "__main__":
    init_db()
    if not BOT_TOKEN:
        log.warning("MAX_TOKEN is not set. Add it in Bothost environment variables.")
    app.run(host="0.0.0.0", port=PORT)
