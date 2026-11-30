import os
import re
from typing import Optional

import requests
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import (
    NoTranscriptFound,
    TranscriptsDisabled,
    VideoUnavailable,
)

YOUTUBE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?"
    r"(?:youtube\.com/(?:watch\?.*v=|live/|shorts/|embed/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})"
)

SUPADATA_TRANSCRIPT_URL = "https://api.supadata.ai/v1/transcript"


def _get_supadata_api_key() -> str:
    return os.environ.get("SUPADATA_API_KEY", "").strip()


def extract_youtube_video_id(text: str) -> Optional[str]:
    match = YOUTUBE_URL_RE.search(text or "")
    return match.group(1) if match else None


def _format_ts(seconds_val: float) -> str:
    total_sec = max(0, int(seconds_val))
    mins, secs = divmod(total_sec, 60)
    hours, mins = divmod(mins, 60)
    return f"{hours:02d}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"


def _format_transcript_text(full_text: str, max_chars: int) -> Optional[str]:
    cleaned = full_text.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_chars:
        half = max_chars // 2
        cleaned = (
            cleaned[:half]
            + "\n\n[... средняя часть длинного видео пропущена для экономии токенов ...]\n\n"
            + cleaned[-half:]
        )
    return cleaned


def _fetch_via_supadata(
    video_id: str,
    languages: tuple[str, ...],
    max_chars: int,
) -> tuple[Optional[str], Optional[str]]:
    api_key = _get_supadata_api_key()
    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    headers = {"x-api-key": api_key}
    params = {
        "url": watch_url,
        "mode": "auto",
    }
    if languages:
        params["lang"] = languages[0]

    try:
        resp = requests.get(
            SUPADATA_TRANSCRIPT_URL,
            headers=headers,
            params=params,
            timeout=20,
        )
    except Exception as exc:
        return None, f"Ошибка запроса к внешнему API субтитров: {exc}"

    if resp.status_code == 404:
        return None, "У этого видео нет доступных субтитров."
    if resp.status_code in (401, 403):
        return None, "Неверный или неактивный ключ SUPADATA_API_KEY."
    if resp.status_code == 429:
        return None, "Превышен лимит запросов у внешнего API субтитров."
    if resp.status_code >= 400:
        return None, f"Внешний API субтитров вернул ошибку {resp.status_code}."

    try:
        data = resp.json() if resp.content else {}
    except ValueError:
        return None, "Внешний API субтитров вернул некорректный ответ."

    content = data.get("content")
    if isinstance(content, str):
        formatted = _format_transcript_text(content, max_chars)
        if formatted:
            return formatted, None

    if isinstance(content, list):
        lines: list[str] = []
        for seg in content:
            if not isinstance(seg, dict):
                continue
            snippet = " ".join((seg.get("text") or "").split())
            if not snippet:
                continue
            offset_ms = seg.get("offset")
            start_sec = (
                (float(offset_ms) / 1000.0)
                if offset_ms is not None
                else float(seg.get("start") or 0)
            )
            lines.append(f"[{_format_ts(start_sec)}] {snippet}")

        formatted = _format_transcript_text("\n".join(lines), max_chars)
        if formatted:
            return formatted, None

    return None, "У этого видео нет доступных субтитров."


def fetch_youtube_transcript(
    video_id: str,
    languages: tuple[str, ...] = ("uk", "ru", "en"),
    max_chars: int = 18000,
) -> tuple[Optional[str], Optional[str]]:
    """Возвращает (текст_с_таймкодами, ошибка). Не падает на длинных видео."""
    if _get_supadata_api_key():
        return _fetch_via_supadata(video_id, languages=languages, max_chars=max_chars)

    try:
        ytt_api = YouTubeTranscriptApi()
        transcript = ytt_api.fetch(video_id, languages=list(languages))

        lines: list[str] = []
        for item in transcript:
            start_sec = float(getattr(item, "start", 0) or 0)
            snippet = " ".join(getattr(item, "text", "").split())
            if snippet:
                lines.append(f"[{_format_ts(start_sec)}] {snippet}")

        formatted = _format_transcript_text("\n".join(lines), max_chars)
        if not formatted:
            return None, "Субтитры пустые."
        return formatted, None

    except (TranscriptsDisabled, NoTranscriptFound):
        return None, "У этого видео нет доступных субтитров на нужных языках."
    except VideoUnavailable:
        return None, "Видео недоступно, удалено или закрыто настройками доступа."
    except Exception as exc:
        return None, f"Не удалось получить субтитры с YouTube: {exc}"
