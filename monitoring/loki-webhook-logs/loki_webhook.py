#!/usr/bin/env python3
from flask import Flask, request, jsonify
import os
import requests
import re
from datetime import datetime, timedelta
import logging

# === Настройка логирования ===
logging.basicConfig(level=logging.DEBUG, format='[%(levelname)s] %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__)

# === Настройки ===
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = int(os.environ.get("TELEGRAM_CHAT_ID", 0))  # общий чат
DEBUG = True

# Проекты → топики в Telegram
PROJECT_TOPICS = {
    "Example Proj Name": int(os.environ.get("TELEGRAM_EXAMPLE_PROJ_TOPIC_ID", 0)) or None,
}

# Loki
LOKI_URL = os.environ.get("LOKI_URL", "http://loki:3100/loki/api/v1/query_range")

# Ограничения
MAX_LOGS_PER_SERVICE = 200
TIME_RANGE_MINUTES = 10
MAX_LINE_LENGTH = 150
MAX_TELEGRAM_LENGTH = 4000

# Фильтры
ANSI_ESCAPE = re.compile(r'\x1B\[[0-?]*[ -/]*[@-~]')
ISO_TIMESTAMP_REGEX = re.compile(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?')
NEST_TIMESTAMP_REGEX = re.compile(r'\d{2}/\d{2}/\d{4}, \d{1,2}:\d{2}:\d{2} [AP]M')

ERROR_KEYWORDS = ["error", "exception", "fail", "fatal", "traceback", "panic"]
IGNORE_PATTERNS = ["Processing KYC application", "LOG RouterExplorer Mapped"]

# === Маппинг alert_name → project_name ===
ALERT_PROJECT_MAP = {
    "Example Proj Name": "Example Proj Name",
}

# === Утилиты ===
def remove_duplicate_messages(msg_list):
    seen = set()
    result = []
    for msg in msg_list:
        key = ISO_TIMESTAMP_REGEX.sub("", msg)
        key = NEST_TIMESTAMP_REGEX.sub("", key)
        key = key.strip()
        if key not in seen:
            seen.add(key)
            result.append(msg)
    return result

def split_text_for_telegram(text):
    parts = []
    while len(text) > MAX_TELEGRAM_LENGTH:
        cut = text[:MAX_TELEGRAM_LENGTH].rfind("\n")
        if cut == -1:
            cut = MAX_TELEGRAM_LENGTH
        parts.append(text[:cut])
        text = text[cut:].lstrip()
    if text:
        parts.append(text)
    return parts

def fetch_logs_for_services(services):
    logs_by_service = {}
    now = datetime.utcnow()
    start_ns = int((now - timedelta(minutes=TIME_RANGE_MINUTES)).timestamp() * 1e9)
    end_ns = int(now.timestamp() * 1e9)

    for service in services:
        query = f'{{compose_service="{service}"}}'
        try:
            resp = requests.get(
                LOKI_URL,
                params={
                    "query": query,
                    "limit": MAX_LOGS_PER_SERVICE,
                    "start": start_ns,
                    "end": end_ns,
                    "direction": "BACKWARD"
                },
                timeout=10
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logs_by_service[service] = [f"Ошибка запроса к Loki: {e}"]
            continue

        service_logs = []
        for stream in data.get("data", {}).get("result", []):
            for _, msg in stream.get("values", []):
                msg_clean = ANSI_ESCAPE.sub('', msg)
                msg_clean = msg_clean.encode('utf-8', errors='ignore').decode('unicode_escape', errors='ignore').strip()

                if any(pat in msg_clean for pat in IGNORE_PATTERNS):
                    continue

                if any(k in msg_clean.lower() for k in ERROR_KEYWORDS):
                    service_logs.append(msg_clean)

        logs_by_service[service] = remove_duplicate_messages(service_logs[:MAX_LOGS_PER_SERVICE])
    return logs_by_service

def format_logs_message(services_logs, alert_name="Grafana Alert"):
    now = datetime.utcnow()
    start = now - timedelta(minutes=TIME_RANGE_MINUTES)
    lines = [
        f"🚨 Alert: {alert_name}",
        f"🕒 Ошибки за последние {TIME_RANGE_MINUTES} минут "
        f"({start.strftime('%Y-%m-%d %H:%M:%S')} — {now.strftime('%Y-%m-%d %H:%M:%S')} UTC)",
        ""
    ]

    for service, msgs in services_logs.items():
        if not msgs:
            continue
        lines.append(f"🧩 Сервис: {service} | Ошибок: {len(msgs)}")
        for msg in msgs:
            short = msg.replace("\n", " ")
            if len(short) > MAX_LINE_LENGTH:
                short = short[:MAX_LINE_LENGTH] + "…"
            lines.append(f"    └─ {short}")
    return "\n".join(lines)

def send_telegram_message(text, project_name=None):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error("Telegram credentials missing")
        return

    topic_id = PROJECT_TOPICS.get(project_name)
    for part in split_text_for_telegram(text):
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": part, "parse_mode": "Markdown"}
        if topic_id:
            payload["message_thread_id"] = topic_id

        try:
            resp = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                data=payload,
                timeout=10
            )
            resp.raise_for_status()
            logger.debug(f"Message sent to chat_id={TELEGRAM_CHAT_ID}, thread_id={topic_id}")
        except Exception as e:
            logger.error(f"Ошибка при отправке Telegram ({project_name}): {e}")
            if topic_id:
                try:
                    fallback = payload.copy()
                    fallback.pop("message_thread_id", None)
                    resp = requests.post(
                        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                        data=fallback,
                        timeout=10
                    )
                    resp.raise_for_status()
                    logger.debug("Fallback message sent to General chat")
                except Exception as ex:
                    logger.error(f"Ошибка fallback: {ex}")

# === Webhook Grafana ===
@app.route("/loki-alert-webhook", methods=["POST"])
def webhook():
    try:
        data = request.get_json(force=True)
    except Exception as e:
        return f"Ошибка разбора JSON: {e}", 400

    alert_name = data.get("commonLabels", {}).get("alertname", "Grafana Alert")

    # Определяем проект по alert_name
    project_name = next(
        (proj for key, proj in ALERT_PROJECT_MAP.items() if key in alert_name),
        "Example Proj Name"
    )

    services = [
        alert["labels"]["compose_service"]
        for alert in data.get("alerts", [])
        if alert.get("status") == "firing" and "compose_service" in alert["labels"]
    ]

    if not services:
        return jsonify({"status": "ok", "message": "Нет сервисов для логов"})

    logs = fetch_logs_for_services(services)

    # --- Добавлено: пропуск пустых алертов ---
    if all(len(msgs) == 0 for msgs in logs.values()):
        logger.info(f"Пустой алерт для {alert_name}, сообщение не отправлено")
        return jsonify({"status": "ok", "message": "Нет ошибок"}), 200

    message = format_logs_message(logs, alert_name)

    if DEBUG:
        logger.debug(f"\n--- {project_name} ---\n{message}\n")

    send_telegram_message(message, project_name)
    return jsonify({"status": "ok", "logs_sent": True, "length": len(message)})

# === Запуск приложения ===
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)

