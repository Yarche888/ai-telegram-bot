import re

try:
  from tavily import TavilyClient
except ImportError:
  TavilyClient = None

TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "").strip()

_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_TTL = 600  # 10 минут
_MAX_PAGE_CHARS = 6000
_MAX_TOOL_CALLS_PER_TURN = 4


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
  client = _get_tavily_client()
  if client is None:
    return []
  resp = client.search(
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
  client = _get_tavily_client()

  if client is not None and hasattr(client, "extract"):
    try:
      ext = client.extract(urls=[clean_url], timeout=12)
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
            " символов, вызовов инструментов: {tool_calls_count})"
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
