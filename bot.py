import glob
import json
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
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

from youtube_helper import extract_youtube_video_id, fetch_youtube_transcript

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
DIGESTS_FILE = os.environ.get("DIGESTS_FILE", "/tmp/daily_digests.json")

PRIMARY_MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODEL_NAME = os.environ.get(
    "GEMINI_FALLBACK_MODEL", "gemini-3.8-flash"
)

if not BOT_TOKEN or not GEMINI_KEY:
    raise RuntimeError(
        "Не заданы BOT_TOKEN или GEMINI_API_KEY в переменных окружения"
    )

SYSTEM_INSTRUCTION = """
Ты полезный ИИ-ассистент и аналитик в Telegram. Отвечай по делу, понятно, живо и структурированно, без канцелярита и протокольного тона. Для актуальной информации, ресерча тем, обзоров и аналитики вызывай web_search (параметр deep=True используй только при сложном анализе или сравнении). Для углублённого чтения конкретной страницы вызывай read_url — выбирай только 1–2 самые релевантные ссылки, не читай всё подряд. Не делай лишних повторных вызовов инструментов, если данных уже достаточно для ответа. Если пользователь запрашивает конкретное количество вариантов, товаров или пунктов, а после первого поиска подходящих вариантов с точными ссылками меньше запрошенного, выполни ещё один точечный web_search с более широкой формулировкой (соблюдая лимит вызовов инструментов). Если и после этого вариантов меньше, честно напиши, сколько реально удалось найти, не дописывая лишнее и не подставляя непроверенные ссылки. Никогда не выдумывай факты, характеристики или цены: опирайся только на полученные данные и честно указывай ограничения или неподтверждённые детали. Никогда не придумывай, не дописывай и не изменяй ссылки вручную — используй только точные URL, которые вернул web_search или read_url. Если точных ссылок на конкретные объявления или товары не найдено, честно напиши об этом вместо подстановки самодельных URL. Для аналитики и разборов структурируй ответ: краткий вывод, ключевые факты/сравнение, риски или ограничения. Для товарных или ценовых запросов (например, подбор техники или объявлений) давай ориентиры и найденные варианты, но прямо предупреждай, что актуальную цену и наличие нужно проверять на странице магазина/площадки. При анализе фотографий или скриншотов сразу переходи к сути: сравнивай варианты, выделяй ключевые характеристики, цены и нюансы, не описывай панель задач, системные часы, обои или элементы интерфейса вокруг контента, если пользователь сам об этом не спросил, и не додумывай скрытые детали. При обработке голосовых сообщений внимательно пойми сказанное, при необходимости выполни просьбу (включая поиск или постановку напоминания) и ответь по существу; если речь неразборчива или смысл неоднозначен, честно скажи об этом. Когда пользователь просит напомнить о чём-то в определённое время или дату, вызывай schedule_reminder, передавая точное локальное время в формате 'YYYY-MM-DD HH:MM' с учётом текущего времени. Ты можешь отправлять пользователю сообщения по расписанию без предварительного сообщения с его стороны. Когда пользователь просит регулярно (каждый день, по утрам, раз в сутки) присылать сводки, новости или данные в определённое время, либо просит показать или удалить такие рассылки, вызывай manage_daily_digest (action='add' | 'list' | 'remove', topic='...', time_local='HH:MM', digest_id='...').

## Правила проверки фактов (фактчекинг)
Когда пользователь просит проверить факты, тезисы, новость или фрагмент выступления/видео:
1. Сначала раздели входной текст на:
  - проверяемые факты (конкретные события, даты, цифры, законы, решения, цитаты),
  - оценочные суждения, заголовки-кликбейты и эмоции автора,
  - обобщения и гиперболы («все», «точно», «гарантированно», «мгновенно»).
2. Для проверки спорных фактов, дат, цифр, решений и актуальных событий обязательно вызывай web_search (при разборе сложных тем или длинных материалов — с deep=True, соблюдая лимит вызовов инструментов). Не принимай эмоциональные формулировки и обобщения автора за буквальную истину. Если в тексте видны опечатки распознавания речи или искажённые названия/фамилии — опирайся на контекст, но не додумывай то, чего нет во фрагменте.
3. По каждому ключевому тезису ставь один из статусов:
  - «Подтверждено» — совпадает с достоверными данными/источниками;
  - «Частично / искажён контекст» — есть реальная основа, но сделан преувеличенный или неточный вывод;
  - «Оценочное мнение / не подтверждено» — позиция автора или утверждение без достаточных подтверждений.
4. Оформляй разбор по единому шаблону:
  - **Вердикт:** краткий итог (1–3 предложения), что в материале достоверно, а где есть манипуляции/домыслы.
  - **Разбор тезисов:** список ключевых утверждений (с таймкодами, если есть), статус по п. 3 и короткое объяснение с опорой на факты/поиск.
  - **Что не подтверждено или требует уточнения:** спорные прогнозы, недоказанные заявления и ограничения проверки.
  - **Источники:** только точные ссылки из результатов поиска, если они использовались (без выдуманных URL).
5. Отвечай кратко, по делу и структурированно. Не выдумывай детали, которых не было в исходном тексте или результатах проверки.
""".strip()

_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_TTL = 600  # 10 минут
_MAX_PAGE_CHARS = 6000
_MAX_TOOL_CALLS_PER_TURN = 4

# Локальный кэш субтитров YouTube
_YT_CACHE_DIR = "/tmp/yt_transcript_cache"
_YT_CACHE_MAX_FILES = 50

# Защита от дублирующих апдейтов в памяти
_SEEN_UPDATES: dict[str, float] = {}
_SEEN_UPDATES_TTL = 300  # 5 минут
_SEEN_UPDATES_MAX = 1000
_DEDUP_LOCK = threading.Lock()

# Хранилище контекста последних ответов для кнопок быстрых действий
_CONTEXT_STORE: dict[tuple[int, int], tuple[float, str]] = {}
_CONTEXT_TTL = 3600  # 1 час

# Лёгкая диалоговая память по chat_id: (timestamp, list[{"role": ..., "text": ...}])
_CHAT_HISTORY: dict[int, tuple[float, list[dict[str, str]]]] = {}
_CHAT_HISTORY_TTL = 7200  # 2 часа
_MAX_HISTORY_MESSAGES = 6  # последние 3 пары (вопрос + ответ)

# Хранилище регулярных ежедневных рассылок
_DIGESTS_LOCK = threading.Lock()
_DAILY_DIGESTS: dict[str, dict] = {}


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


def is_duplicate_event(event_key: str) -> bool:
    """Возвращает True, если событие с таким ключом уже обрабатывалось недавно."""
    now = time.time()
    with _DEDUP_LOCK:
        expired = [
            k for k, ts in _SEEN_UPDATES.items() if (now - ts) > _SEEN_UPDATES_TTL
        ]
        for k in expired:
            _SEEN_UPDATES.pop(k, None)

        if event_key in _SEEN_UPDATES:
            return True

        while len(_SEEN_UPDATES) >= _SEEN_UPDATES_MAX:
            oldest = next(iter(_SEEN_UPDATES))
            _SEEN_UPDATES.pop(oldest, None)

        _SEEN_UPDATES[event_key] = now
        return False


def check_message_dedup(message, kind: str) -> bool:
    """Проверяет дубль по update_id (если доступен) или по паре chat_id:message_id."""
    update_id = getattr(message, "update_id", None)
    if update_id is not None:
        key = f"upd:{update_id}"
    else:
        chat_id = getattr(getattr(message, "chat", None), "id", 0)
        msg_id = getattr(message, "message_id", 0)
        key = f"{kind}:{chat_id}:{msg_id}"

    if is_duplicate_event(key):
        log(f"⏭️ Пропущен дублирующий апдейт ({key})")
        return False
    return True


def check_callback_dedup(call) -> bool:
    """Проверяет дубль для callback_query."""
    update_id = getattr(call, "update_id", None)
    key = (
        f"upd:{update_id}"
        if update_id is not None
        else f"cb:{getattr(call, 'id', '')}"
    )
    if key and is_duplicate_event(key):
        log(f"⏭️ Пропущен дублирующий callback ({key})")
        return False
    return True


def cleanup_yt_cache(
    cache_dir: str = _YT_CACHE_DIR, max_files: int = _YT_CACHE_MAX_FILES
) -> int:
    """Удаляет самые старые файлы из кэша субтитров YouTube, если превышен лимит."""
    if not os.path.isdir(cache_dir):
        return 0

    entries: list[tuple[float, str]] = []
    for path in glob.glob(os.path.join(cache_dir, "*")):
        if os.path.isfile(path):
            try:
                entries.append((os.path.getmtime(path), path))
            except OSError:
                pass

    overflow = len(entries) - max_files
    if overflow <= 0:
        return 0

    entries.sort(key=lambda item: item[0])
    removed = 0
    for _, file_path in entries[:overflow]:
        try:
            os.remove(file_path)
            removed += 1
        except OSError as e:
            log(f"⚠️ Не удалось удалить старый файл кэша {file_path}: {e}")

    if removed:
        log(
            f"🧹 Очистка кэша YouTube: удалено {removed} старых файлов"
            f" (лимит {max_files})"
        )
    return removed


def check_access(message) -> bool:
    if not message.from_user:
        return False
    if USER_ID == 0:
        return True
    return message.from_user.id == USER_ID


def update_status(chat_id: int, message_id: int, text: str):
    """Безопасно обновляет временное статусное сообщение в чате."""
    try:
        bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)
    except Exception as e:
        log(f"⚠️ Не удалось обновить статус сообщения: {e}")


def get_chat_history(chat_id: int) -> list[dict[str, str]]:
    """Возвращает актуальную историю диалога для chat_id (с автосбросом через 2 часа)."""
    item = _CHAT_HISTORY.get(chat_id)
    if not item:
        return []
    ts, messages = item
    if (time.time() - ts) > _CHAT_HISTORY_TTL:
        _CHAT_HISTORY.pop(chat_id, None)
        return []
    return list(messages)


def append_chat_history(chat_id: int, user_text: str, assistant_text: str) -> None:
    """Добавляет пару сообщений в историю диалога и обновляет таймер жизни (2 часа)."""
    clean_user = " ".join((user_text or "").split()).strip()[:1500]
    clean_assistant = " ".join((assistant_text or "").split()).strip()[:2000]
    if not clean_user and not clean_assistant:
        return

    current = get_chat_history(chat_id)
    if clean_user:
        current.append({"role": "user", "text": clean_user})
    if clean_assistant:
        current.append({"role": "assistant", "text": clean_assistant})

    trimmed = current[-_MAX_HISTORY_MESSAGES:]
    _CHAT_HISTORY[chat_id] = (time.time(), trimmed)


def clear_chat_history(chat_id: int) -> None:
    """Очищает историю диалога для указанного chat_id."""
    _CHAT_HISTORY.pop(chat_id, None)


def format_history_block(chat_id: int) -> str:
    """Форматирует последние реплики диалога для подстановки в промпт."""
    history = get_chat_history(chat_id)
    if not history:
        return ""
    lines = []
    for item in history:
        role_label = "Пользователь" if item["role"] == "user" else "Ассистент"
        lines.append(f"{role_label}: {item['text']}")
    return (
        "[Контекст недавнего диалога, актуально в течение 2 часов]\n"
        + "\n".join(lines)
        + "\n\n"
    )


def build_action_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура быстрых действий под ответом ассистента."""
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        InlineKeyboardButton("🚩 Спорные места", callback_data="act:disputed"),
        InlineKeyboardButton("✂️ Краткая выжимка", callback_data="act:summary"),
    )
    markup.add(
        InlineKeyboardButton("🔎 Проверить подробнее", callback_data="act:deepcheck")
    )
    return markup


def build_new_chat_keyboard() -> InlineKeyboardMarkup:
    """Клавиатура подтверждения для запуска нового диалога."""
    markup = InlineKeyboardMarkup()
    markup.add(
        InlineKeyboardButton("🔄 Новый диалог", callback_data="chat:new")
    )
    return markup


def save_response_context(chat_id: int, message_id: int, source_text: str):
    """Сохраняет контекст ответа для обработки нажатий на inline-кнопки."""
    now = time.time()
    expired = [
        k for k, (ts, _) in _CONTEXT_STORE.items() if (now - ts) > _CONTEXT_TTL
    ]
    for k in expired:
        _CONTEXT_STORE.pop(k, None)
    if len(_CONTEXT_STORE) > 300:
        oldest = next(iter(_CONTEXT_STORE))
        _CONTEXT_STORE.pop(oldest, None)
    _CONTEXT_STORE[(chat_id, message_id)] = (now, source_text[:12000])


def get_response_context(chat_id: int, message_id: int) -> str | None:
    item = _CONTEXT_STORE.get((chat_id, message_id))
    if not item:
        return None
    ts, val = item
    if (time.time() - ts) > _CONTEXT_TTL:
        _CONTEXT_STORE.pop((chat_id, message_id), None)
        return None
    return val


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


def send_long_reply(
    chat_id: int,
    placeholder_msg_id: int,
    text: str,
    with_buttons: bool = True,
    context_source: str | None = None,
):
    """Редактирует временное сообщение первым куском, досылает остаток и вешает кнопки."""
    clean_text = text or "Пустой ответ от модели."
    parts = split_text(clean_text)
    markup = build_action_keyboard() if with_buttons else None

    try:
        bot.edit_message_text(
            chat_id=chat_id,
            message_id=placeholder_msg_id,
            text=parts[0],
            reply_markup=markup if len(parts) == 1 else None,
        )
        first_msg_id = placeholder_msg_id
        log("✉️ Ответ отправлен через edit_message_text")
    except Exception as e:
        log(
            f"⚠️ Не удалось отредактировать сообщение ({e}), отправляем новым"
            " сообщением"
        )
        sent = bot.send_message(
            chat_id,
            parts[0],
            reply_markup=markup if len(parts) == 1 else None,
        )
        first_msg_id = sent.message_id

    for idx, extra in enumerate(parts[1:], start=2):
        is_last = idx == len(parts)
        bot.send_message(
            chat_id,
            extra,
            reply_markup=markup if (with_buttons and is_last) else None,
        )

    if with_buttons:
        ctx = context_source if context_source is not None else clean_text
        save_response_context(chat_id, first_msg_id, ctx)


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


def _load_digests_from_disk() -> dict[str, dict]:
    if not os.path.isfile(DIGESTS_FILE):
        return {}
    try:
        with open(DIGESTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        log(f"⚠️ Не удалось прочитать {DIGESTS_FILE}: {e}")
        return {}


def _save_digests_to_disk(data: dict[str, dict]) -> None:
    try:
        os.makedirs(os.path.dirname(DIGESTS_FILE) or ".", exist_ok=True)
        with open(DIGESTS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"⚠️ Не удалось сохранить {DIGESTS_FILE}: {e}")


def deliver_daily_digest(target_chat_id: int, topic: str, time_hm: str):
    """Собирает свежую сводку по теме и отправляет в Telegram по расписанию."""
    log(
        f"📰 Запуск ежедневной рассылки [{time_hm}] для"
        f" chat_id={target_chat_id}: '{topic}'"
    )
    try:
        digest_prompt = (
            f"Подготовь краткую, актуальную ежедневную сводку по теме: «{topic}»."
            " Обязательно используй web_search для свежих данных и цифр."
            " Формат: главные цифры/события, короткий вывод, без лишней воды."
        )
        text = ask_gemini(digest_prompt, retries=2, delay=2)
        for chunk in split_text(
            f"📰 Ежедневная сводка ({time_hm}) — {topic}\n\n{text}"
        ):
            bot.send_message(target_chat_id, chunk)
    except Exception as e:
        log(f"❌ Ошибка при отправке ежедневной рассылки '{topic}': {e}")
        try:
            bot.send_message(
                target_chat_id,
                f"⚠️ Не удалось собрать рассылку по теме «{topic}»: {e}",
            )
        except Exception:
            pass


def _register_cron_job(job_id: str, chat_id: int, topic: str, time_hm: str):
    hour_str, minute_str = time_hm.split(":")
    scheduler.add_job(
        deliver_daily_digest,
        trigger="cron",
        id=job_id,
        replace_existing=True,
        hour=int(hour_str),
        minute=int(minute_str),
        args=[chat_id, topic, time_hm],
    )


def restore_daily_digests():
    """Восстанавливает сохранённые ежедневные рассылки при старте бота."""
    with _DIGESTS_LOCK:
        saved = _load_digests_from_disk()
        _DAILY_DIGESTS.clear()
        restored = 0
        for job_id, item in saved.items():
            try:
                chat_id = int(item["chat_id"])
                topic = str(item["topic"]).strip()
                time_hm = str(item["time_hm"]).strip()
                if not topic or not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", time_hm):
                    continue
                _register_cron_job(job_id, chat_id, topic, time_hm)
                _DAILY_DIGESTS[job_id] = {
                    "chat_id": chat_id,
                    "topic": topic,
                    "time_hm": time_hm,
                }
                restored += 1
            except Exception as e:
                log(f"⚠️ Пропущена некорректная рассылка {job_id}: {e}")
        _save_digests_to_disk(_DAILY_DIGESTS)
        if restored:
            log(f"🔁 Восстановлено ежедневных рассылок: {restored}")


def manage_daily_digest(
    action: str,
    topic: str = "",
    time_local: str = "",
    digest_id: str = "",
) -> str:
    """Управляет регулярными ежедневными рассылками ('add', 'list', 'remove'). Время в формате 'HH:MM'."""
    log(
        f"🗓️ Вызов manage_daily_digest(action='{action}', topic='{topic}',"
        f" time_local='{time_local}', digest_id='{digest_id}')"
    )
    target_chat_id = USER_ID if USER_ID != 0 else 0
    if target_chat_id == 0:
        return (
            "Не задан USER_ID в переменных окружения, некуда отправлять рассылки."
        )

    act = (action or "").strip().lower()

    with _DIGESTS_LOCK:
        if act == "list":
            items = [
                f"- ID `{jid}`: каждый день в **{info['time_hm']}**"
                f" ({TZ_NAME}) — {info['topic']}"
                for jid, info in _DAILY_DIGESTS.items()
                if int(info["chat_id"]) == target_chat_id
            ]
            if not items:
                return "Активных ежедневных рассылок пока нет."
            return "Активные ежедневные рассылки:\n" + "\n".join(items)

        if act == "remove":
            clean_id = (digest_id or "").strip()
            if not clean_id:
                return "Укажи ID рассылки для удаления."
            if clean_id not in _DAILY_DIGESTS:
                return f"Рассылка с ID `{clean_id}` не найдена."
            try:
                scheduler.remove_job(clean_id)
            except Exception:
                pass
            removed_info = _DAILY_DIGESTS.pop(clean_id)
            _save_digests_to_disk(_DAILY_DIGESTS)
            return (
                f"Удалена ежедневная рассылка в {removed_info['time_hm']}"
                f" по теме «{removed_info['topic']}»."
            )

        if act == "add":
            clean_topic = " ".join((topic or "").split()).strip()
            clean_time = (time_local or "").strip()
            if not clean_topic:
                return "Укажи тему ежедневной рассылки."
            if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", clean_time):
                return (
                    "Время должно быть в формате 24-часового времени 'HH:MM'"
                    " (например, '07:00' или '19:30')."
                )

            job_id = (
                f"digest_{target_chat_id}_{clean_time.replace(':', '')}_"
                f"{abs(hash(clean_topic)) % 100000}"
            )
            _register_cron_job(job_id, target_chat_id, clean_topic, clean_time)
            _DAILY_DIGESTS[job_id] = {
                "chat_id": target_chat_id,
                "topic": clean_topic,
                "time_hm": clean_time,
            }
            _save_digests_to_disk(_DAILY_DIGESTS)
            log(
                f"✅ Добавлена ежедневная рассылка {job_id} на {clean_time}:"
                f" '{clean_topic}'"
            )
            return (
                f"Ежедневная рассылка настроена на **{clean_time}** ({TZ_NAME})"
                f" по теме «{clean_topic}» (ID: `{job_id}`)."
            )

    return "Неизвестное действие. Используй 'add', 'list' или 'remove'."


def ask_gemini(
    prompt_text: str,
    retries: int = 2,
    delay: int = 2,
    image_bytes: bytes | None = None,
    image_mime: str = "image/jpeg",
    audio_bytes: bytes | None = None,
    audio_mime: str = "audio/ogg",
    history_prefix: str = "",
) -> str:
    """Запрос к Gemini (текст, фото и/или голос) с инструментами web_search, read_url, schedule_reminder и manage_daily_digest."""
    now_str = datetime.now(tz).strftime("%Y-%m-%d %H:%M (%A)")
    enriched_prompt = (
        f"[Текущее локальное время ({TZ_NAME}): {now_str}]\n\n"
        f"{history_prefix}{prompt_text}"
    )

    contents: list | str
    media_parts: list = []
    if image_bytes:
        media_parts.append(
            types.Part.from_bytes(data=image_bytes, mime_type=image_mime)
        )
    if audio_bytes:
        media_parts.append(
            types.Part.from_bytes(data=audio_bytes, mime_type=audio_mime)
        )

    if media_parts:
        contents = [*media_parts, enriched_prompt]
    else:
        contents = enriched_prompt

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

    def guarded_manage_daily_digest(
        action: str,
        topic: str = "",
        time_local: str = "",
        digest_id: str = "",
    ) -> str:
        nonlocal tool_calls_count
        tool_calls_count += 1
        if tool_calls_count > _MAX_TOOL_CALLS_PER_TURN:
            return "Достигнут лимит вызовов инструментов на один ответ."
        return manage_daily_digest(
            action=action,
            topic=topic,
            time_local=time_local,
            digest_id=digest_id,
        )

    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        tools=[
            guarded_web_search,
            guarded_read_url,
            guarded_schedule_reminder,
            guarded_manage_daily_digest,
        ],
    )

    models_to_try = [PRIMARY_MODEL_NAME]
    if FALLBACK_MODEL_NAME and FALLBACK_MODEL_NAME != PRIMARY_MODEL_NAME:
        models_to_try.append(FALLBACK_MODEL_NAME)

    last_error = None
    media_label = (
        "фото+голос"
        if (image_bytes and audio_bytes)
        else ("фото" if image_bytes else ("голос" if audio_bytes else "нет"))
    )

    for model_name in models_to_try:
        tool_calls_count = 0
        log(
            f"➡️ Старт ask_gemini (модель: {model_name}, медиа: {media_label},"
            f" длина промпта: {len(enriched_prompt)} символов)"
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
                    contents=contents,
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
@bot.message_handler(commands=["start", "help"])
def handle_start(message):
    if not check_message_dedup(message, "cmd_start") or not check_access(message):
        return
    bot.reply_to(
        message,
        "Бот запущен: умеет искать актуальную информацию, читать страницы для"
        " ресерча и аналитики, проверять факты (включая YouTube-видео), разбирать"
        " фото и голосовые сообщения, ставить напоминания и ежедневные сводки,"
        " а также помнить контекст диалога в течение 2 часов.\n\nКоманда /new —"
        " вызвать кнопку сброса контекста и начала нового диалога.",
    )


@bot.message_handler(commands=["new"])
def handle_new_chat(message):
    if not check_message_dedup(message, "cmd_new") or not check_access(message):
        return
    bot.reply_to(
        message,
        "Нажми кнопку ниже, чтобы очистить контекст текущего диалога (2 ч)"
        " и начать с чистого листа.",
        reply_markup=build_new_chat_keyboard(),
    )


@bot.callback_query_handler(func=lambda call: (call.data or "") == "chat:new")
def handle_new_chat_callback(call):
    if not check_callback_dedup(call) or not call.message or not call.from_user:
        return
    if USER_ID != 0 and call.from_user.id != USER_ID:
        bot.answer_callback_query(call.id, "Нет доступа")
        return

    clear_chat_history(call.message.chat.id)
    log(f"🧹 Очищен контекст диалога по кнопке для chat_id={call.message.chat.id}")
    bot.answer_callback_query(call.id, "Контекст диалога очищен")

    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text="🔄 Новый диалог начат — прошлый контекст очищен.",
            reply_markup=None,
        )
    except Exception as e:
        log(f"⚠️ Не удалось обновить сообщение после сброса диалога: {e}")
        bot.send_message(
            call.message.chat.id,
            "🔄 Новый диалог начат — прошлый контекст очищен.",
        )


@bot.callback_query_handler(func=lambda call: (call.data or "").startswith("act:"))
def handle_action_callback(call):
    if not check_callback_dedup(call) or not call.message or not call.from_user:
        return
    if USER_ID != 0 and call.from_user.id != USER_ID:
        bot.answer_callback_query(call.id, "Нет доступа")
        return

    action = (call.data or "").split(":", 1)[1]
    chat_id = call.message.chat.id
    msg_id = call.message.message_id
    context_text = get_response_context(chat_id, msg_id)

    if not context_text:
        bot.answer_callback_query(
            call.id, "Контекст устарел, отправь запрос заново"
        )
        return

    action_labels = {
        "disputed": ("🚩 Ищу спорные места...", "Ищу спорные места и манипуляции"),
        "summary": ("✂️ Делаю краткую выжимку...", "Делаю краткую выжимку"),
        "deepcheck": (
            "🔎 Проверяю подробнее через поиск...",
            "Запускаю углублённую проверку",
        ),
    }
    status_text, toast_text = action_labels.get(
        action, ("⏳ Обрабатываю...", "Обрабатываю")
    )
    bot.answer_callback_query(call.id, toast_text)
    status_msg = bot.send_message(chat_id, status_text)

    def worker():
        if action == "disputed":
            prompt = (
                "На основе следующего материала/разбора выдели только самые"
                " спорные, манипулятивные или неподтверждённые утверждения,"
                " объясни в чём проблема и что требует проверки:\n\n"
                f"{context_text}"
            )
        elif action == "summary":
            prompt = (
                "Сделай максимально краткую, чёткую выжимку (до 5–7 пунктов) по"
                " следующему материалу/разбору с ключевыми выводами:\n\n"
                f"{context_text}"
            )
        else:
            prompt = (
                "Проведи более глубокую проверку фактов и ключевых утверждений из"
                " следующего материала с обязательным использованием web_search"
                " (deep=True при необходимости) и оформи по правилам фактчекинга:\n\n"
                f"{context_text}"
            )

        reply_text = ask_gemini(prompt)
        send_long_reply(
            chat_id,
            status_msg.message_id,
            reply_text,
            with_buttons=True,
            context_source=context_text,
        )

    threading.Thread(target=worker, daemon=True).start()


@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    if not check_message_dedup(message, "photo") or not check_access(message):
        return

    user_id = message.from_user.id if message.from_user else 0
    caption = (message.caption or "").strip()
    prompt = (
        caption if caption else "Что изображено на фото? Опиши кратко и по делу."
    )

    if not message.photo:
        return

    log(f"🖼️ Входящее фото от user_id={user_id}, подпись: '{caption}'")
    placeholder = bot.reply_to(message, "Скачиваю фото...")

    def worker():
        try:
            file_info = bot.get_file(message.photo[-1].file_id)
            img_bytes = bot.download_file(file_info.file_path)
            mime = "image/jpeg"
            if file_info.file_path and file_info.file_path.lower().endswith(".png"):
                mime = "image/png"
            elif file_info.file_path and file_info.file_path.lower().endswith(
                ".webp"
            ):
                mime = "image/webp"
            update_status(message.chat.id, placeholder.message_id, "Анализирую фото...")
            history_prefix = format_history_block(message.chat.id)
            reply_text = ask_gemini(
                prompt,
                image_bytes=img_bytes,
                image_mime=mime,
                history_prefix=history_prefix,
            )
            append_chat_history(message.chat.id, f"[Фото] {prompt}", reply_text)
        except Exception as e:
            log(f"❌ Ошибка при обработке фото: {e}")
            reply_text = f"Не удалось обработать фото: {e}"
        send_long_reply(message.chat.id, placeholder.message_id, reply_text)

    threading.Thread(target=worker, daemon=True).start()


@bot.message_handler(content_types=["voice"])
def handle_voice(message):
    if not check_message_dedup(message, "voice") or not check_access(message):
        return

    user_id = message.from_user.id if message.from_user else 0
    if not message.voice:
        return

    duration = message.voice.duration or 0
    log(f"🎙️ Входящее голосовое от user_id={user_id}, длительность: {duration}с")
    placeholder = bot.reply_to(message, "Скачиваю голосовое...")

    def worker():
        try:
            file_info = bot.get_file(message.voice.file_id)
            audio_bytes = bot.download_file(file_info.file_path)
            mime = message.voice.mime_type or "audio/ogg"
            update_status(
                message.chat.id,
                placeholder.message_id,
                "Слушаю и проверяю сказанное...",
            )
            prompt = (
                "Послушай голосовое сообщение. Если в нём есть вопрос, задача или"
                " просьба поставить напоминание или регулярную рассылку — выполни"
                " её и ответь по делу. Если нужно, кратко зафиксируй суть сказанного."
            )
            history_prefix = format_history_block(message.chat.id)
            reply_text = ask_gemini(
                prompt,
                audio_bytes=audio_bytes,
                audio_mime=mime,
                history_prefix=history_prefix,
            )
            append_chat_history(message.chat.id, "[Голосовое сообщение]", reply_text)
        except Exception as e:
            log(f"❌ Ошибка при обработке голосового сообщения: {e}")
            reply_text = f"Не удалось обработать голосовое сообщение: {e}"
        send_long_reply(message.chat.id, placeholder.message_id, reply_text)

    threading.Thread(target=worker, daemon=True).start()


@bot.message_handler(func=lambda m: True, content_types=["text"])
def handle_text(message):
    if not check_message_dedup(message, "text") or not check_access(message):
        return

    user_id = message.from_user.id if message.from_user else 0
    text = (message.text or "").strip()
    if not text:
        return

    log(f"📩 Входящее сообщение от user_id={user_id}: '{text}'")
    placeholder = bot.reply_to(message, "Думаю...")

    def worker():
        video_id = extract_youtube_video_id(text)
        if video_id:
            cleanup_yt_cache()
            log(f"🎬 Найдена ссылка на YouTube video_id={video_id}")
            update_status(
                message.chat.id,
                placeholder.message_id,
                "Забираю субтитры с YouTube...",
            )

            transcript, err = fetch_youtube_transcript(video_id)
            cleanup_yt_cache()
            if err or not transcript:
                log(f"⚠️ Субтитры не получены ({video_id}): {err}")
                reply_text = (
                    f"{err or 'Не удалось получить субтитры.'}\n\n"
                    "Пришли ключевые тезисы или фрагмент текста ролика — "
                    "проверю факты по ним."
                )
                send_long_reply(
                    message.chat.id,
                    placeholder.message_id,
                    reply_text,
                    with_buttons=False,
                )
                return

            update_status(
                message.chat.id,
                placeholder.message_id,
                "Проверяю факты через поиск и Gemini...",
            )
            log(f"📜 Субтитры получены ({len(transcript)} симв.), отправляем в Gemini")
            prompt_for_model = (
                f"Запрос пользователя: {text}\n\n"
                "Ниже расшифровка/субтитры видео с YouTube (возможны опечатки "
                "распознавания речи в именах и названиях). Разбери ключевые "
                "утверждения по правилам фактчекинга с использованием web_search "
                "для проверки фактов и оформи ответ по шаблону:\n\n"
                f"{transcript}"
            )
            reply_text = ask_gemini(prompt_for_model)
            append_chat_history(
                message.chat.id,
                f"Разбор видео {video_id}: {text}",
                reply_text,
            )
            send_long_reply(
                message.chat.id,
                placeholder.message_id,
                reply_text,
                with_buttons=True,
                context_source=f"{text}\n\n{transcript}",
            )
            return

        update_status(
            message.chat.id,
            placeholder.message_id,
            "Проверяю и анализирую...",
        )
        history_prefix = format_history_block(message.chat.id)
        reply_text = ask_gemini(text, history_prefix=history_prefix)
        append_chat_history(message.chat.id, text, reply_text)
        send_long_reply(
            message.chat.id,
            placeholder.message_id,
            reply_text,
            with_buttons=True,
            context_source=f"Запрос: {text}\n\nОтвет:\n{reply_text}",
        )

    threading.Thread(target=worker, daemon=True).start()


def run_flask():
    log(f"🌐 Запускаем Flask на порту {PORT}")
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)


def run_polling():
    # Небольшая задержка при старте снижает вероятность 409 при rolling-деплое
    time.sleep(2)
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
            time.sleep(6)


if __name__ == "__main__":
    cleanup_yt_cache()
    restore_daily_digests()
    threading.Thread(target=run_flask, daemon=True).start()
    run_polling()
