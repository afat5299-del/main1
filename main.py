import os
import runpy
import requests

MAX_TOKEN = os.getenv("MAX_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
WEBHOOK_URL = "https://bot-1797886118-7650-lxcekl.bothost.tech/webhook"

if not MAX_TOKEN:
    print("ОШИБКА: переменная MAX_TOKEN не задана")
else:
    payload = {
        "url": WEBHOOK_URL,
        "update_types": [
            "message_created",
            "bot_started",
            "bot_stopped"
        ]
    }

    if WEBHOOK_SECRET:
        payload["secret"] = WEBHOOK_SECRET

    try:
        response = requests.post(
            "https://platform-api2.max.ru/subscriptions",
            headers={
                "Authorization": MAX_TOKEN,
                "Content-Type": "application/json"
            },
            json=payload,
            timeout=20
        )

        print("Регистрация Webhook. HTTP:", response.status_code)
        print("Ответ MAX:", response.text[:1500])

    except Exception as error:
        print("Ошибка регистрации Webhook:", str(error))

print("Запускаем приложение бота...")
runpy.run_path("bot_app.py", run_name="__main__")