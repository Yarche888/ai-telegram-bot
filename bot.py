import os
import time
from threading import Thread
from datetime import datetime, timedelta
import telebot
from flask import Flask
from google import genai
from google.genai.errors import APIError
from apscheduler.schedulers.background import BackgroundScheduler

# Загружаем переменные окружения
BOT_TOKEN = os.environ.get("BOT_TOKEN")
USER_ID = int(os.environ.get("USER_ID", 0))
GEMINI_KEY = os.environ.get("GEMINI_API_KEY")


def log(msg: str):
    """Печатает лог с меткой времени и немедленным сбросом буфера для Render."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


# Инициализируем клиент с таймаутом (в секундах), чтобы запрос не висел вечно
client = genai.Client(
    api_key=GEMINI_KEY,
    http_options={"api_version": "v1beta", "timeout": 120},
)

bot = telebot.TeleBot(BOT_TOKEN)

# Инициализируем планировщик для будильников и напоминаний
scheduler = BackgroundScheduler()
scheduler.start()


def check_access(message):
    return message.from_user and message.from_user.id == USER_ID


def ask_gemini(prompt_text, retries=3, delay=5):
    """Запрос через управляемого агента с версией v1beta"""
    log(f"➡️ Старт ask_gemini (длина промпта: {len(prompt_text)} символов)")
    for attempt in range(retries):
        t0 = time.time()
        try:
            log(f"📡 Попытка {attempt + 1}/{retries}: вызываем client.interactions.create...")
            interaction = client.interactions.create(
                agent="antigravity-preview-09-2026",
                input=prompt_text,
                environment="remote",
            )
            elapsed = round(time.time() - t0, 1)
            log(f"✅ Ответ от interactions.create получен за {elapsed} сек")

            if interaction and interaction.output_text:
                log(f"📝 Длина ответа: {len(interaction.output_text)} символов")
                return interaction.output_text
            else:
                log("⚠️ Агент вернул пустой output_text")
                return "⚠️ Агент вернул пустой ответ."
        except APIError as e:
            elapsed = round(time.time() - t0, 1)
            log(f"❌ APIError на попытке {attempt + 1} (через {elapsed} сек): {e}")
            if "429" in str(e) or "ResourceExhausted" in str(e):
                if attempt < retries - 1:
                    log(f"⚠️ Превышен лимит запросов (429). Ждем {delay} сек...")
                    time.sleep(delay)
                    continue
                else:
                    return "❌ Лимит запросов исчерпан, попробуй позже."
            else:
                return f"❌ Ошибка API Gemini: {e}"
        except Exception as e:
            elapsed = round(time.time() - t0, 1)
            log(f"💥 Неожиданная ошибка на попытке {attempt + 1} (через {elapsed} сек): {type(e).__name__}: {e}")
            if attempt < retries - 1:
                log(f"🔄 Повтор через {delay} сек...")
                time.sleep(delay)
                continue
            return f"❌ Ошибка при обращении к агенту ({type(e).__name__}): {e}"


def send_long_reply(message, status_msg, text):
    """Редактирует статусное сообщение или разбивает длинный ответ на части по 4000 символов."""
    max_len = 4000
    if len(text) <= max_len:
        try:
            bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=status_msg.message_id,
                text=text,
            )
            log("✉️ Ответ отправлен через edit_message_text")
            return
        except Exception as e:
            log(f"⚠️ Не удалось отредактировать статусное сообщение: {e}")
            bot.reply_to(message, text)
            log("✉️ Ответ отправлен через reply_to")
            return

    # Если текст длинный — первую часть кладём в status_msg, остальное досылаем следом
    chunks = [text[i : i + max_len] for i in range(0, len(text), max_len)]
    log(f"✂️ Ответ длинный ({len(text)} симв.), режем на {len(chunks)} частей")
    try:
        bot.edit_message_text(
            chat_id=message.chat.id,
            message_id=status_msg.message_id,
            text=chunks[0],
        )
    except Exception as e:
        log(f"⚠️ Ошибка редактирования первой части: {e}")
        bot.reply_to(message, chunks[0])

    for idx, chunk in enumerate(chunks[1:], start=2):
        bot.send_message(message.chat.id, chunk)
        log(f"✉️ Отправлена часть {idx}/{len(chunks)}")


def trigger_alarm(chat_id, text):
    """Функция будильника, которая сработает в назначенное время"""
    try:
        bot.send_message(
            chat_id,
            f"⏰ **Вставай! Время пришло!**\n\n💬 Заметка: {text}",
            parse_mode="Markdown",
        )
        log(f"⏰ Будильник сработал для chat_id={chat_id}")
    except Exception as e:
        log(f"⚠️ Ошибка отправки будильника: {e}")


@bot.message_handler(commands=["start"])
def send_welcome(message):
    log(f"📩 Команда /start от user_id={message.from_user.id}")
    if not check_access(message):
        bot.reply_to(message, "Доступ запрещен.")
        return
    bot.reply_to(
        message,
        "Привет! Бот на агенте (v1beta) запущен и готов к работе.\n\n"
        "⏰ Чтобы поставить будильник, используй команду:\n"
        "`/alarm ЧЧ:ММ Текст напоминания` (например: `/alarm 07:30 Вставать и пить кофе`)",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=["alarm"])
def set_alarm(message):
    log(f"📩 Команда /alarm от user_id={message.from_user.id}: {message.text}")
    if not check_access(message):
        bot.reply_to(message, "Доступ запрещен.")
        return

    args = message.text.split(maxsplit=2)
    if len(args) < 2:
        bot.reply_to(
            message,
            "⚠️ Укажи время в формате ЧЧ:ММ. Пример:\n`/alarm 07:30 Вставать!`",
            parse_mode="Markdown",
        )
        return

    time_str = args[1]
    alarm_text = args[2] if len(args) > 2 else "Пора просыпаться!"

    try:
        now = datetime.now()
        alarm_time = datetime.strptime(time_str, "%H:%M").replace(
            year=now.year, month=now.month, day=now.day
        )

        if alarm_time <= now:
            alarm_time += timedelta(days=1)

        scheduler.add_job(
            trigger_alarm,
            "date",
            run_date=alarm_time,
            args=[message.chat.id, alarm_text],
        )

        bot.reply_to(
            message,
            f"✅ Будильник успешно установлен на **{alarm_time.strftime('%Y-%m-%d %H:%M')}**!",
            parse_mode="Markdown",
        )
    except ValueError:
        bot.reply_to(message, "❌ Неверный формат времени. Используй ЧЧ:ММ (например, 07:30).")


@bot.message_handler(func=lambda message: True)
def handle_message(message):
    user_id = message.from_user.id if message.from_user else None
    text_preview = (message.text or "")[:80].replace("\n", " ")
    log(f"📩 Входящее сообщение от user_id={user_id}: '{text_preview}'")

    if not check_access(message):
        log(f"⛔ Отказ в доступе для user_id={user_id}")
        bot.reply_to(message, "Доступ запрещен.")
        return

    status_msg = bot.reply_to(message, "⏳ Секунду, агент анализирует запрос...")
    ai_response = ask_gemini(message.text)
    send_long_reply(message, status_msg, ai_response)


# Настройка Flask для Render и Keep-Alive пингера
app = Flask(__name__)


@app.route("/")
def index():
    return "Bot is running!"


def run_flask():
    app.run(host="0.0.0.0", port=10000)


if __name__ == "__main__":
    log("⏳ Ожидание завершения предыдущих сессий...")
    time.sleep(3)

    log("🔄 Сбрасываем вебхуки и запускаем пуллинг...")
    bot.remove_webhook()
    try:
        bot.delete_webhook(drop_pending_updates=True)
    except Exception as e:
        log(f"⚠️ Ошибка при удалении вебхука: {e}")

    t_flask = Thread(target=run_flask, daemon=True)
    t_flask.start()
    log("🌐 Flask запущен на порту 10000")

    offset = 0
    while True:
        try:
            updates = bot.get_updates(offset=offset, timeout=20)
            for update in updates:
                offset = update.update_id + 1
                bot.process_new_updates([update])
        except Exception as e:
            log(f"⚠️ Ошибка пуллинга: {e}")
            time.sleep(3)
