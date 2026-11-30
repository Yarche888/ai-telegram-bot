import os
import re
import threading
import time
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from ddgs import DDGS
from flask import Flask
from google import genai
from google.genai import types
from google.genai.errors import APIError
import pytz
import requests
import telebot

try:
  from tavily import TavilyClient
except ImportError:
  TavilyClient = None

# Загружаем переменные окружения
BOT_TOKEN = os.environ.get("BOT_TOKEN")
USER_ID = int(os.environ.get("USER_ID", "0"))
GEMINI_KEY = os.environ.get("GEMINI_API_KEY")
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "").strip()
BRAVE_API_KEY = os.environ.get("BRAVE_API_KEY", "").strip()
PORT = int(os.environ.get("PORT", "10000"))
TZ_NAME = os.environ.get("TZ", "Europe/Kyiv")

PRIMARY_MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODEL_NAME = os.environ.get(
    "GEMINI_FALLBACK_MODEL", "gemini-3.8-flash"
)

if not BOT_TOKEN or not GEMINI_KEY:
  raise RuntimeError(
      "Не заданы BOT_TOKEN или GEMINI_API_KEY в переменных окружения"
  )

SYSTEM_INSTRUCTION = (
    "Ты полезный ИИ-ассистент и аналитик в Telegram. Отвечай по делу,"
    " понятно и структурированно. Для актуальной информации, ресерча тем,"
    " обзоров и аналитики вызывай web_search (параметр deep=True используй"
    " только при сложном анализе или сравнении). Для углублённого чтения"
    " конкретной страницы вызывай read_url — выбирай только 1–2 самые"
    " релевантные ссылки, не читай всё подряд. Не делай лишних повторных"
    " вызовов инструментов, если данных уже достаточно для ответа. Никогда не"
    " выдумывай факты, ссылки, характеристики или цены: опирайся только на"
    " полученные данные и честно указывай ограничения или неподтверждённые"
    " детали. Для аналитики и разборов структурируй ответ: краткий вывод,"
    " ключевые факты/сравнение, риски или ограничения. Для товарных или"
    " ценовых запросов (например, подбор техники или объявлений) давай"
    " ориентиры и найденные варианты, но прямо предупреждай, что актуальную"
    " цену и наличие нужно проверять на странице магазина/площадки. Когда"
    " пользователь просит напомнить о чём-то в определённое время или дату,"
    " вызывай schedule_reminder, передавая точное локальное время в формате"
    " 'YYYY-MM-DD HH:MM' с учётом текущего времени."
)

_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_TTL = 600  # 10 минут
_MAX_PAGE_CHARS = 6000
_MAX_TOOL_CALLS_PER_TURN = 4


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


def is_quota_error(err: Exception) -> bool:
  """Проверяет, связана ли ошибка с исчерпанием квоты (429 RESOURCE_EXHAUSTED)."""
  err_str = str(err)
  return (
      getattr(err, "code", None) == 429
      or "429" in err_str
      or "RESOURCE_EXHAUSTED" in err_str
  )


def _cache_get(key: str) -> str | None:
  item = _CACHE.get(key)
  if not item:
    return None
  ts, val = item
  if (time.time() - ts) > _CACHE_TTL:
    _CACHE.pop(key, None)
    return None
  return val


def _cache_set(key: str, val: str) -> None:
  if len(_CACHE) > 200:
    oldest_key = next(iter(_CACHE))
    _CACHE.pop(oldest_key, None)
  _CACHE[key] = (time.time(), val)


def _get_tavily_client():
  if not TAVILY_API_KEY or TavilyClient is None:
    return None
  return TavilyClient(api_key=TAVILY_API_KEY)


def _search_tavily(query: str, count: int = 5, deep: bool = False) -> list[str]:
  tavily_client = _get_tavily_client()
  if tavily_client is None:
    return []
  resp = tavily_client.search(
      query=query,
      search_depth="advanced" if deep else "basic",
      max_results=count,
      include_raw_content=False,
      timeout=12,
  )
  lines = []
  for item in (resp or {}).get("results") or []:
    title = (item.get("title") or "Без заголовка").strip()
    desc = " ".join(((item.get("content") or "").strip()).split())[:500]
    url = (item.get("url") or "").strip()
    lines.append(f"- {title}: {desc} ({url})")
  return lines[:count]


def _search_brave(query: str, count: int = 5) -> list[str]:
  resp = requests.get(
      "https://api.search.brave.com/res/v1/web/search",
      headers={
          "Accept": "application/json",
          "X-Subscription-Token": BRAVE_API_KEY,
      },
      params={"q": query, "count": count},
      timeout=8,
  )
  resp.raise_for_status()
  items = resp.json().get("web", {}).get("results", []) or []
  lines = []
  for item in items[:count]:
    title = (item.get("title") or "").strip()
    desc = (item.get("description") or "").strip()
    url = (item.get("url") or "").strip()
    lines.append(f"- {title}: {desc} ({url})")
  return lines


def _search_ddg(query: str, count: int = 4) -> list[str]:
  lines = []
  with DDGS(timeout=5) as ddgs:
    results = list(ddgs.text(query, max_results=count))
  for item in results[:count]:
    title = (item.get("title") or "").strip()
    body = (item.get("body") or "").strip()
    href = (item.get("href") or "").strip()
    lines.append(f"- {title}: {body} ({href})")
  return lines


def _strip_html_basic(html: str) -> str:
  html = re.sub(
      r"<(script|style|noscript|svg|header|footer|nav)[^>]*>.*?</\1>",
      " ",
      html,
      flags=re.S | re.I,
  )
  text = re.sub(r"<[^>]+>", " ", html)
  return re.sub(r"\s+", " ", text).strip()


def web_search(query: str, deep: bool = False) -> str:
  """Ищет актуальную информацию в интернете для ресерча и аналитики."""
  clean_query = " ".join((query or "").split()).strip()
  if not clean_query:
    return "Пустой поисковый запрос."

  log(f"🔎 Вызов web_search(query='{clean_query}', deep={deep})")
  cache_key = f"search:{'deep' if deep else 'basic'}:{clean_query.lower()}"
  cached = _cache_get(cache_key)
  if cached:
    log("⚡ Возвращён кэшированный результат web_search")
    return cached

  lines: list[str] = []

  if TAVILY_API_KEY:
    try:
      lines = _search_tavily(clean_query, count=5, deep=deep)
      log(f"✅ Tavily вернул {len(lines)} результатов")
    except Exception as e:
      log(f"⚠️ Ошибка Tavily ({e}), пробуем резерв...")

  if not lines and BRAVE_API_KEY:
    try:
      lines = _search_brave(clean_query, count=5)
      log(f"✅ Brave Search вернул {len(lines)} результатов")
    except Exception as e:
      log(f"⚠️ Ошибка Brave Search ({e}), пробуем резервный DuckDuckGo...")

  if not lines:
    try:
      lines = _search_ddg(clean_query, count=4)
      log(f"✅ DuckDuckGo вернул {len(lines)} результатов")
    except Exception as e:
      log(f"❌ Ошибка резервного поиска DuckDuckGo: {e}")
      return (
          "Не удалось выполнить поиск в интернете из-за временной ошибки"
          " поискового провайдера."
      )

  if not lines:
    return "По этому запросу ничего не найдено."

  result = "Результаты поиска:\n" + "\n".join(lines)
  _cache_set(cache_key, result)
  return result


def read_url(url: str) -> str:
  """Читает содержимое конкретной веб-страницы для глубокого ресерча и анализа."""
  clean_url = (url or "").strip()
  if not clean_url.startswith(("http://", "https://")):
    return "Некорректный URL. Укажите ссылку начиная с http:// или https://."

  log(f"📖 Вызов read_url(url='{clean_url}')")
  cache_key = f"url:{clean_url}"
  cached = _cache_get(cache_key)
  if cached:
    log("⚡ Возвращён кэшированный текст страницы")
    return cached

  content = ""
  tavily_client = _get_tavily_client()

  if tavily_client is not None and hasattr(tavily_client, "extract"):
    try:
      ext = tavily_client.extract(urls=[clean_url], timeout=12)
      results = (ext or {}).get("results") or []
      if results:
        content = (
            results[0].get("raw_content") or results[0].get("content") or ""
        ).strip()
    except Exception as e:
      log(f"⚠️ Tavily extract не сработал для {clean_url}: {e}")

  if not content:
    try:
      resp = requests.get(
          clean_url,
          timeout=7,
          headers={"User-Agent": "Mozilla/5.0 (compatible; ResearchBot/1.0)"},
      )
      resp.raise_for_status()
      content = _strip_html_basic(resp.text)
    except Exception as e:
      log(f"❌ Не удалось загрузить {clean_url}: {e}")
      return f"Не удалось прочитать страницу {clean_url}."

  content = " ".join(content.split())[:_MAX_PAGE_CHARS]
  if not content:
    return f"На странице {clean_url} не удалось найти текстовое содержимое."

  output = f"Источник: {clean_url}\nТекст:\n{content}"
  _cache_set(cache_key, output)
  return output


def deliver_reminder(target_chat_id: int, reminder_text: str):
  """Отправляет сработавшее напоминание в Telegram."""
  log(
      f"⏰ Сработало напоминание для chat_id={target_chat_id}: '{reminder_text}'"
  )
  try:
    bot.send_message(target_chat_id, f"🔔 Напоминание: {reminder_text}")
  except Exception as e:
    log(f"❌ Не удалось отправить напоминание: {e}")


def schedule_reminder(reminder_text: str, run_at_local: str) -> str:
  """Планирует напоминание на дату и время в формате 'YYYY-MM-DD HH:MM' по часовому поясу бота."""
  log(
      f"🗓️ Вызов schedule_reminder(text='{reminder_text}',"
      f" run_at='{run_at_local}')"
  )
  target_chat_id = USER_ID if USER_ID != 0 else 0
  if target_chat_id == 0:
    return (
        "Не задан USER_ID в переменных окружения, некуда отправить напоминание."
    )

  try:
    naive_dt = datetime.strptime(run_at_local.strip(), "%Y-%m-%d %H:%M")
    aware_dt = tz.localize(naive_dt)
  except ValueError:
    return (
        "Ошибка формата даты. Передай дату и время строго в формате 'YYYY-MM-DD"
        " HH:MM'."
    )

  now_local = datetime.now(tz)
  if aware_dt <= now_local:
    aware_dt = now_local + timedelta(minutes=1)

  job = scheduler.add_job(
      deliver_reminder,
      trigger="date",
      run_date=aware_dt,
      args=[target_chat_id, reminder_text.strip()],
  )
  formatted = aware_dt.strftime("%d.%m.%Y в %H:%M")
  log(f"✅ Напоминание поставлено (job_id={job.id}) на {formatted}")
  return f"Напоминание успешно запланировано на {formatted}: «{reminder_text.strip()}»."


def ask_gemini(prompt_text: str, retries: int = 2, delay: int = 2) -> str:
  """Запрос к Gemini с инструментами web_search, read_url и schedule_reminder."""
  now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M (%A)")
  enriched_prompt = (
      f"[Текущее локальное время ({TZ_NAME}): {now_str}]\n\n{prompt_text}"
  )

  tool_calls_count = 0

  def guarded_web_search(query: str, deep: bool = False) -> str:
    nonlocal tool_calls_count
    tool_calls_count += 1
    if tool_calls_count > _MAX_TOOL_CALLS_PER_TURN:
      return (
          "Достигнут лимит вызовов инструментов на один ответ. Сформируй"
          " итоговый ответ на основе уже собранных данных."
      )
    return web_search(query, deep=deep)

  def guarded_read_url(url: str) -> str:
    nonlocal tool_calls_count
    tool_calls_count += 1
    if tool_calls_count > _MAX_TOOL_CALLS_PER_TURN:
      return (
          "Достигнут лимит вызовов инструментов на один ответ. Сформируй"
          " итоговый ответ на основе уже прочитанных материалов."
      )
    return read_url(url)

  def guarded_schedule_reminder(reminder_text: str, run_at_local: str) -> str:
    nonlocal tool_calls_count
    tool_calls_count += 1
    if tool_calls_count > _MAX_TOOL_CALLS_PER_TURN:
      return "Достигнут лимит вызовов инструментов на один ответ."
    return schedule_reminder(reminder_text, run_at_local)

  config = types.GenerateContentConfig(
      system_instruction=SYSTEM_INSTRUCTION,
      tools=[guarded_web_search, guarded_read_url, guarded_schedule_reminder],
  )

  models_to_try = [PRIMARY_MODEL_NAME]
  if FALLBACK_MODEL_NAME and FALLBACK_MODEL_NAME != PRIMARY_MODEL_NAME:
    models_to_try.append(FALLBACK_MODEL_NAME)

  last_error = None

  for model_name in models_to_try:
    tool_calls_count = 0
    log(
        f"➡️ Старт ask_gemini (модель: {model_name}, длина промпта:"
        f" {len(enriched_prompt)} символов)"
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
            contents=enriched_prompt,
            config=config,
        )
        elapsed = time.time() - t0
        answer = (response.text or "").strip()
        log(
            f"✅ Ответ получен за {elapsed:.1f} сек (длина: {len(answer)}"
            f" символов, вызовов инструментов: {tool_calls_count})"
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
      "Не удалось получить ответ от Gemini API по настроенным моделям."
      f" Попробуй чуть позже или проверь квоты в Google AI Studio.\n\nДетали:"
      f" {last_error}"
  )


# === КОМАНДЫ И ОБРАБОТЧИКИ ===
# === КОМАНДЫ И ОБРАБОТЧИКИ ===
@bot.message_handler(commands=["start", "help"])
def handle_start(message):
  if not check_access(message):
    return
  bot.reply_to(
      message,
      "Бот запущен: умеет искать актуальную информацию, читать страницы для"
      " ресерча и аналитики, а также ставить напоминания по времени.",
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
