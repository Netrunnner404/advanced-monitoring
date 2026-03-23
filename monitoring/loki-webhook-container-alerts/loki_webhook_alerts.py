import os
import threading
import requests
import json
from flask import Flask, request, jsonify

app = Flask(__name__)

# Основной чат для всех алертов (группа)
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")  # -100xxxxxxxxxx

# Опционально: project -> message_thread_id
PROJECT_TOPICS = {
    "Some-proj-name": os.environ.get("TELEGRAM_EXAMPLE_PROJ_TOPIC_ID"),
    # Добавьте другие проекты при необходимости
}

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"


def send_telegram(message, topic_id=None):
    """Отправка сообщения в Telegram с логированием ошибок."""
    payload = {
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML"
    }

    if topic_id:
        payload["message_thread_id"] = int(topic_id)

    try:
        r = requests.post(TELEGRAM_API, json=payload, timeout=5)
        r.raise_for_status()
        print(f"[INFO] Telegram sent successfully. Thread ID: {topic_id}")
        return True
    except Exception as e:
        print(f"[ERROR] Telegram send failed: {e}. Payload: {json.dumps(payload)}")
        return False


def send_telegram_async(message, topic_id=None):
    """Асинхронная отправка через поток."""
    threading.Thread(
        target=send_telegram,
        args=(message, topic_id),
        daemon=True
    ).start()


@app.route("/loki-alert-webhook-alerts", methods=["POST"])
def handle_alerts():
    data = request.json
    if not data:
        return jsonify({"error": "no json"}), 400

    print("[INFO] Received alert payload:")
    print(json.dumps(data, indent=2))

    alerts = data.get("alerts", [])
    if not alerts:
        return jsonify({"status": "no alerts"}), 200

    for i, alert in enumerate(alerts):
        # Если alert это строка, пробуем распарсить в dict
        if isinstance(alert, str):
            try:
                alert = json.loads(alert)
            except json.JSONDecodeError:
                print(f"[WARN] Cannot parse alert #{i}: {alert}")
                continue

        if not isinstance(alert, dict):
            print(f"[WARN] Unexpected alert type #{i}: {type(alert)} - {alert}")
            continue

        labels = alert.get("labels", {})
        annotations = alert.get("annotations", {})

        project = labels.get("project", "unknown")
        alertname = labels.get("alertname", "unknown")
        summary = annotations.get("summary", "")
        description = annotations.get("description", "")
        status = alert.get("status", "firing")  # firing или resolved

        # Эмодзи по статусу
        if status == "firing":
            emoji = "🚨"
        elif status == "resolved":
            emoji = "✅"
        else:
            emoji = "ℹ️"

        msg_lines = [
            f"{emoji} <b>{alertname}</b>",
            f"<b>Status:</b> {status}",
            f"<b>Project:</b> {project}",
            f"<b>Summary:</b> {summary}",
        ]
        if description:
            msg_lines.append(f"<b>Description:</b>\n{description}")

        if status == "resolved":
            msg_lines.append("Контейнер восстановлен ✅")

        msg = "\n".join(msg_lines)

        topic_id = PROJECT_TOPICS.get(project)
        send_telegram_async(msg, topic_id)

    return jsonify({"status": "ok"}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001)
