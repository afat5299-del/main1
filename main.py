import os
import json
import hmac
import sqlite3
import logging
import re
from contextlib import contextmanager
from pathlib import Path
from flask import Flask, request, jsonify
import requests
import certifi

BASE_DIR = Path(__file__).resolve().parent
MAX_API = "https://platform-api2.max.ru"
MAX_TOKEN = os.getenv("MAX_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
ADMIN_IDS = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
ANKETA_URL = os.getenv("ANKETA_URL", "https://clck.ru/3Xmyex").strip()
PORT = int(os.getenv("PORT", "3000"))
DATABASE_PATH = os.getenv("DATABASE_PATH", str(BASE_DIR / "data" / "users.sqlite3"))
CA_BUNDLE = BASE_DIR / "combined-ca-bundle.pem"
CUSTOM_CA = BASE_DIR / "mincifry_bundle.pem"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("max-recruitment-bot")
app = Flask(__name__)

def prepare_ca_bundle():
    """Match the working Telegram→MAX project: certifi bundle + Minцифры bundle.
    If mincifry_bundle.pem is not present, convert available .cer files to PEM.
    SSL verification always remains enabled.
    """
    parts = [Path(certifi.where()).read_bytes()]
    if CUSTOM_CA.exists():
        parts.append(CUSTOM_CA.read_bytes())
    else:
        import ssl
        candidates = [
            BASE_DIR / "Russian_Trusted_Root_CA.cer",
            BASE_DIR / "Russian_Trusted_Sub_CA.cer",
            BASE_DIR / "Russian_Trusted_Sub_CA_2024.cer",
            BASE_DIR / "russiantrustedca.cer",
            BASE_DIR / "2F0CB09BE3550EF17EC4F29C90ABD18BFCAAD63A.cer",
        ]
        for path in candidates:
            if not path.exists():
                continue
            raw = path.read_bytes()
            if b"-----BEGIN CERTIFICATE-----" in raw:
                parts.append(raw)
            else:
                try:
                    parts.append(ssl.DER_cert_to_PEM_cert(raw).encode("ascii"))
                except Exception:
                    log.warning("Не удалось распознать сертификат %s; пропускаем", path.name)
    CA_BUNDLE.write_bytes(b"\n".join(parts) + b"\n")
    log.info("CA bundle подготовлен: %s", CA_BUNDLE.name)
    return str(CA_BUNDLE)

try:
    CA_BUNDLE = prepare_ca_bundle()
except Exception:
    log.exception("Не удалось подготовить CA bundle")
    raise

@contextmanager
def db():
    Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id TEXT PRIMARY KEY,
                name TEXT,
                username TEXT,
                phone TEXT,
                first_seen TEXT DEFAULT CURRENT_TIMESTAMP,
                last_seen TEXT DEFAULT CURRENT_TIMESTAMP,
                status TEXT DEFAULT 'started'
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT,
                event_type TEXT,
                payload TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

def api_request(method, path, *, params=None, payload=None, timeout=25):
    if not MAX_TOKEN:
        raise RuntimeError("Не задана переменная окружения MAX_TOKEN")
    response = requests.request(
        method, f"{MAX_API}{path}", params=params,
        headers={"Authorization": MAX_TOKEN, "Content-Type": "application/json"},
        json=payload, timeout=timeout, verify=CA_BUNDLE
    )
    try:
        data = response.json()
    except ValueError:
        data = {"response": response.text[:1000]}
    if not response.ok:
        raise RuntimeError(f"MAX API {path}: HTTP {response.status_code}: {data}")
    return data

def save_user(user_id, name="", username="", phone=None, status="started"):
    with db() as conn:
        conn.execute("""
            INSERT INTO users(user_id, name, username, phone, status)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
              name=CASE WHEN excluded.name!='' THEN excluded.name ELSE users.name END,
              username=CASE WHEN excluded.username!='' THEN excluded.username ELSE users.username END,
              phone=COALESCE(excluded.phone, users.phone),
              last_seen=CURRENT_TIMESTAMP,
              status=CASE WHEN excluded.status!='started' THEN excluded.status ELSE users.status END
        """, (str(user_id), name or "", username or "", phone, status))

def send_message(user_id, text, attachments=None):
    body = {"text": text}
    if attachments:
        body["attachments"] = attachments
    return api_request("POST", "/messages", params={"user_id": str(user_id)}, payload=body)

def contact_keyboard():
    return [{
        "type": "inline_keyboard",
        "payload": {
            "buttons": [[{"type": "request_contact", "text": "Поделиться номером телефона"}]]
        }
    }]

def send_welcome(user_id):
    return send_message(
        user_id,
        "Здравствуйте! 👋\n\nЧтобы продолжить оформление заявки на работу, нажмите кнопку ниже и поделитесь номером телефона. После этого отправлю ссылку на анкету.",
        contact_keyboard()
    )

def get_user_from_update(update):
    user = update.get("user") or {}
    message = update.get("message") or {}
    sender = message.get("sender") or update.get("user") or {}
    user_id = sender.get("user_id") or update.get("user_id") or update.get("chat_id")
    name = sender.get("name") or ""
    username = sender.get("username") or ""
    return str(user_id) if user_id is not None else "", name, username, message

def extract_phone(message):
    """Extract a shared phone from MAX's message body attachments.

    MAX places attachments under message.body.attachments and commonly returns
    a contact payload with vcf_info rather than a phone_number field.
    """
    body = message.get("body") or {}
    attachments = body.get("attachments") or message.get("attachments") or []
    for attachment in attachments:
        if attachment.get("type") != "contact":
            continue
        payload = attachment.get("payload") or {}
        contact = payload.get("contact") or payload
        phone = (contact.get("phone_number") or contact.get("phone") or
                 payload.get("phone_number") or payload.get("phone"))
        if phone:
            return str(phone).strip()
        vcf_info = payload.get("vcf_info") or contact.get("vcf_info") or ""
        # VCF phone entries look like TEL;TYPE=cell:+79991234567
        match = re.search(r"(?im)^TEL[^:]*:([^\r\n]+)", vcf_info)
        if match:
            return match.group(1).strip()
    return None

def is_admin(user_id):
    result = str(user_id).strip() == "164402757"
    log.info("Проверка администратора: user_id=%s, is_admin=%s", user_id, result)
    return result

def handle_admin_command(user_id, text):
    command, _, rest = text.partition(" ")
    rest = rest.strip()
    if command == "/stats":
        with db() as conn:
            total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            phones = conn.execute("SELECT COUNT(*) FROM users WHERE phone IS NOT NULL AND phone!=''").fetchone()[0]
        send_message(user_id, f"Пользователей: {total}\nС телефонами: {phones}")
    elif command == "/find":
        if not rest:
            send_message(user_id, "Формат: /find телефон_или_имя")
            return
        pattern = f"%{rest}%"
        with db() as conn:
            rows = conn.execute("SELECT user_id,name,username,phone,first_seen FROM users WHERE name LIKE ? OR username LIKE ? OR phone LIKE ? OR user_id LIKE ? ORDER BY first_seen DESC LIMIT 20",
                                (pattern, pattern, pattern, pattern)).fetchall()
        if not rows:
            send_message(user_id, "Ничего не найдено.")
        else:
            send_message(user_id, "\n".join(
                f"ID: {r['user_id']} | {r['name'] or '-'} | @{r['username'] or '-'} | {r['phone'] or '-'}"
                for r in rows
            ))
    elif command == "/send":
        target, sep, body = rest.partition(" ")
        if not sep or not target or not body:
            send_message(user_id, "Формат: /send ID_пользователя текст сообщения")
            return
        send_message(target, body)
        send_message(user_id, "Сообщение отправлено.")
    elif command == "/broadcast":
        if not rest:
            send_message(user_id, "Формат: /broadcast текст сообщения")
            return
        with db() as conn:
            ids = [r[0] for r in conn.execute("SELECT user_id FROM users").fetchall()]
        sent, failed = 0, 0
        for target in ids:
            try:
                send_message(target, rest)
                sent += 1
            except Exception:
                failed += 1
                log.exception("Ошибка рассылки пользователю %s", target)
        send_message(user_id, f"Рассылка завершена. Отправлено: {sent}; ошибок: {failed}.")
    else:
        send_message(user_id, "Команды администратора:\n/stats — статистика\n/find запрос — поиск\n/send ID текст — написать пользователю\n/broadcast текст — рассылка")

def process_update(update):
    update_type = update.get("update_type", "")
    if update_type in ("bot_started", "message_chat_created"):
        user = update.get("user") or {}
        user_id = user.get("user_id") or update.get("chat_id")
        if user_id is None:
            return
        save_user(user_id, user.get("name", ""), user.get("username", ""))
        send_welcome(user_id)
        return
    if update_type != "message_created":
        log.info("Пропускаем update_type=%s", update_type)
        return
    user_id, name, username, message = get_user_from_update(update)
    if not user_id:
        log.warning("В update нет user_id: %s", json.dumps(update, ensure_ascii=False)[:1000])
        return
    text = (message.get("body") or {}).get("text") or message.get("text") or ""
    phone = extract_phone(message)
    if phone:
        log.info("Контакт получен от user_id=%s", user_id)
    save_user(user_id, name, username, phone, "contact_received" if phone else "message")
    if is_admin(user_id) and text.startswith("/"):
        handle_admin_command(user_id, text)
    elif phone:
        send_message(user_id, f"Спасибо! Номер получен. Теперь заполните анкету:\n{ANKETA_URL}")
        with db() as conn:
            conn.execute("UPDATE users SET status='form_sent', last_seen=CURRENT_TIMESTAMP WHERE user_id=?", (str(user_id),))
    elif text.strip().lower() in ("/start", "start", "начать"):
        send_welcome(user_id)
    elif text.strip():
        send_message(user_id, f"Чтобы продолжить, нажмите кнопку и поделитесь номером телефона.\n\nСсылка на анкету: {ANKETA_URL}", contact_keyboard())
    else:
        send_welcome(user_id)

@app.get("/")
def health():
    return jsonify({"service": "MAX recruitment bot", "status": "ok"})

@app.get("/health")
def health_alias():
    return jsonify({"status": "ok"})

@app.post("/webhook")
def webhook():
    if WEBHOOK_SECRET:
        supplied = request.headers.get("X-Max-Bot-Api-Secret", "")
        if not hmac.compare_digest(supplied, WEBHOOK_SECRET):
            return jsonify({"error": "unauthorized"}), 401
    update = request.get_json(silent=True) or {}
    try:
        process_update(update)
    except Exception:
        log.exception("Ошибка обработки Webhook")
        # Return 200 so MAX doesn't hammer the same malformed update indefinitely;
        # error is retained in service logs.
    return jsonify({"ok": True}), 200

def register_webhook():
    if not MAX_TOKEN:
        log.warning("MAX_TOKEN не задан; регистрация Webhook пропущена.")
        return
    url = os.getenv("WEBHOOK_URL", "").strip()
    if not url:
        log.warning("WEBHOOK_URL не задан. После запуска добавьте публичный адрес Bothost + /webhook в WEBHOOK_URL.")
        return
    payload = {"url": url, "update_types": ["message_created", "bot_started", "message_chat_created"]}
    if WEBHOOK_SECRET:
        payload["secret"] = WEBHOOK_SECRET
    try:
        result = api_request("POST", "/subscriptions", payload=payload)
        log.info("Webhook зарегистрирован: %s", result)
    except Exception as exc:
        log.error("Не удалось зарегистрировать Webhook: %s", exc)

if __name__ == "__main__":
    init_db()
    register_webhook()
    log.info("Запускаем MAX recruitment bot на порту %s", PORT)
    app.run(host="0.0.0.0", port=PORT)
