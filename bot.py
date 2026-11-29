import os
import threading
import time
from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask
from google import genai
from google.genai import types
from google.genai.errors import APIError
import pytz
import telebot

# Загружаем переменные окружения
BOT_TOKEN = os.environ.get("BOT_TOKEN")
USER_ID = int(os.environ.get("USER_ID", "0"))
GEMINI_KEY = os.environ.get("GEMINI_API_KEY")
PORT = int(os.environ.get("PORT", "10000"))
TZ_NAME = os.environ.get("TZ", "Europe/Kyiv")

PRIMARY_MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODEL_NAME = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash")

if not BOT_TOKEN or not GEMINI_KEY:
  raise RuntimeError("Не заданы BOT_TOKEN или GEMINI_API_KEY в переменных окружения")

SYSTEM_INSTRUCTION = (
    "Ты полезный ассистент в Telegram. Отвечай по делу, понятно и структурированно. "
    "Когда нужна актуальная информация из интернета (погода, цены, наличие товаров, ссылки и обзоры), "
    "используй встроенный поиск Google. Если не можешь оформить заказ напрямую на сайте, "
    "честно скажи об этом и дай конкретные варианты, ссылки или параметры для поиска."
)

SEARCH_KEYWORDS = (
    "погод",
    "цен",
    "курс",
    "новост",
    "найд",
    "купи",
    "наличи",
    "обзор",
    "сравн",
    "актуальн",
    "сегодня",
    "сейчас",
    "расписан",
    "матч",
    "счет",
    "счёт",
    "ссылк",
    "где купить",
    "сколько стоит",
)


def log(msg: str):
  """Печатает лог с меткой времени и немедленным сбросом буфера для Render."""
  ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
  print(f"[{ts}] {msg}", flush=True)


client = genai.Client(api_key=GEMINI_KEY)
bot = telebot.TeleBot(BOT_TOKEN)

tz = pytz.timezone(TZ_NAME)
scheduler = BackgroundScheduler(timezone=tz)
scheduler.start()

app = Flask(__name__)


@app.route("/")
@app.route("/health")
def health():
  return "OK", 200


def check_access(message) -> bool:
  if not message.from_user:
    return False
  if USER_ID == 0:
    return True
  return message.from_user.id == USER_ID


def split_text(text: str, limit: int = 4000) -> list[str]:
  """Режет длинный ответ на куски под лимит Telegram."""
  if len(text) <= limit:
    return [text]
  chunks = []
  while text:
    if len(text) <= limit:
      chunks.append(text)
      break
    cut = text.rfind("\n", 0, limit)
    if cut == -1:
      cut = text.rfind(" ", 0, limit)
    if cut <= 0:
      cut = limit
    chunks.append(text[:cut].strip())
    text = text[cut:].strip()
  return [c for c in chunks if c]


def send_long_reply(chat_id: int, placeholder_msg_id: int, text: str):
  """Редактирует временное сообщение первым куском и досылает остаток."""
  parts = split_text(text or "Пустой ответ от модели.")
  try:
    bot.edit_message_text(
        chat_id=chat_id, message_id=placeholder_msg_id, text=parts[0]
    )
    log("✉️ Ответ отправлен через edit_message_text")
  except Exception as e:
    log(
        f"⚠️ Не удалось отредактировать сообщение ({e}), отправляем новым"
        " сообщением"
    )
    bot.send_message(chat_id, parts[0])

  for extra in parts[1:]:
    bot.send_message(chat_id, extra)


def extract_grounding_links(response) -> list[str]:
  """Достаёт уникальные ссылки из метаданных Google Search Grounding, если они есть."""
  links = []
  seen = set()
  try:
    candidates = getattr(response, "candidates", None) or []
    for cand in candidates:
      meta = getattr(cand, "grounding_metadata", None)
      chunks = getattr(meta, "grounding_chunks", None) or []
      for ch in chunks:
        web = getattr(ch, "web", None)
        uri = getattr(web, "uri", None) if web else None
        title = getattr(web, "title", None) if web else None
        if uri and uri not in seen:
          seen.add(uri)
          label = title.strip() if title else uri
          links.append(f"• {label}: {uri}")
  except Exception as e:
    log(f"⚠️ Не удалось извлечь ссылки поиска: {e}")
  return links


def needs_search(prompt_text: str) -> bool:
  """Определяет, нужен ли для запроса поиск Google."""
  q = prompt_text.lower().strip()
  if len(q) <= 12 and not any(k in q for k in SEARCH_KEYWORDS):
    return False
  return any(k in q for k in SEARCH_KEYWORDS) or ("?" in q and len(q) > 25)


def is_quota_error(err: Exception) -> bool:
  """Проверяет, связана ли ошибка с исчерпанием квоты (429 RESOURCE_EXHAUSTED)."""
  err_str = str(err)
  return (
      getattr(err, "code", None) == 429
      or "429" in err_str
      or "RESOURCE_EXHAUSTED" in err_str
  )


def ask_gemini(prompt_text: str, retries: int = 2, delay: int = 2) -> str:
  """Запрос к Gemini с умным подключением Google Search и защитой от лишних 429."""
  use_search = needs_search(prompt_text)
  config = types.GenerateContentConfig(
      system_instruction=SYSTEM_INSTRUCTION,
      tools=[types.Tool(google_search=types.GoogleSearch())] if use_search else [],
  )

  models_to_try = [PRIMARY_MODEL_NAME]
  if FALLBACK_MODEL_NAME and FALLBACK_MODEL_NAME != PRIMARY_MODEL_NAME:
    models_to_try.append(FALLBACK_MODEL_NAME)

  last_error = None

  for model_name in models_to_try:
    log(
        f"➡️ Старт ask_gemini (модель: {model_name}, поиск: {use_search}, "
        f"длина промпта: {len(prompt_text)} символов)"
    )
    for attempt in range(1, retries + 1):
      t0 = time.time()
      try:
        log(
            f"📡 Попытка {attempt}/{retries} [{model_name}]: вызываем"
            " client.models.generate_content..."
        )
        response = client.models.generate_content(
            model=model_name,
            contents=prompt_text,
            config=config,
        )
        elapsed = time.time() - t0
        answer = (response.text or "").strip()
        sources = extract_grounding_links(response) if use_search else []
        if sources:
          answer = f"{answer}\n\nИсточники:\n" + "\n".join(sources[:5])

        log(
            f"✅ Ответ получен за {elapsed:.1f} сек (длина: {len(answer)}"
            " символов)"
        )
        return answer or "Модель вернула пустой ответ."

      except APIError as e:
        elapsed = time.time() - t0
        last_error = e
        log(
            f"❌ APIError на попытке {attempt} [{model_name}] (за"
            f" {elapsed:.1f} сек): {e}"
        )
        if is_quota_error(e):
          break
        if attempt < retries:
          time.sleep(delay)

      except Exception as e:
        elapsed = time.time() - t0
        last_error = e
        log(
            f"❌ Неожиданная ошибка на попытке {attempt} [{model_name}] (за"
            f" {elapsed:.1f} сек): {e}"
        )
        if is_quota_error(e):
          break
        if attempt < retries:
          time.sleep(delay)

  return (
      "Сейчас исчерпан лимит запросов (429 RESOURCE_EXHAUSTED) по доступным"
      " моделям бесплатного уровня Gemini API. Попробуй чуть позже или проверь"
      f" квоты в Google AI Studio.\n\nДетали: {last_error}"
  )


# === ТВОИ КОМАНДЫ И ОБРАБОТЧИКИ ===
@bot.message_handler(commands=["start", "help"])
def handle_start(message):
  if not check_access(message):
    return
  bot.reply_to(
      message,
      "Бот запущен и подключён к Gemini с поиском Google. Напиши запрос.",
  )


@bot.message_handler(func=lambda m: True, content_types=["text"])
def handle_text(message):
  if not check_access(message):
    return

  user_id = message.from_user.id if message.from_user else 0
  text = (message.text or "").strip()
  if not text:
    return

  log(f"📩 Входящее сообщение от user_id={user_id}: '{text}'")
  placeholder = bot.reply_to(message, "Думаю...")

  def worker():
    reply_text = ask_gemini(text)
    send_long_reply(message.chat.id, placeholder.message_id, reply_text)

  threading.Thread(target=worker, daemon=True).start()


def run_flask():
  log(f"🌐 Запускаем Flask на порту {PORT}")
  app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)


def run_polling():
  log("🔄 Сбрасываем вебхуки и запускаем пуллинг...")
  try:
    bot.remove_webhook()
  except Exception as e:
    log(f"⚠️ Ошибка при удалении вебхука: {e}")

  while True:
    try:
      bot.infinity_polling(
          timeout=30, long_polling_timeout=20, skip_pending=True
      )
    except Exception as e:
      log(f"⚠️ Ошибка пуллинга: {e}")
      time.sleep(3)


if __name__ == "__main__":
  threading.Thread(target=run_flask, daemon=True).start()
  run_polling()
