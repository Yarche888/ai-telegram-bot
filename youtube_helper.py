import re
from typing import Optional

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


def extract_youtube_video_id(text: str) -> Optional[str]:
    match = YOUTUBE_URL_RE.search(text or "")
    return match.group(1) if match else None


def fetch_youtube_transcript(
    video_id: str,
    languages: tuple[str, ...] = ("uk", "ru", "en"),
    max_chars: int = 18000,
) -> tuple[Optional[str], Optional[str]]:
    """Возвращает (текст_с_таймкодами, ошибка). Не падает на длинных видео."""
    try:
        ytt_api = YouTubeTranscriptApi()
        transcript = ytt_api.fetch(video_id, languages=list(languages))

        lines: list[str] = []
        for item in transcript:
            start_sec = int(getattr(item, "start", 0))
            mins, secs = divmod(start_sec, 60)
            hours, mins = divmod(mins, 60)
            ts = (
                f"{hours:02d}:{mins:02d}:{secs:02d}"
                if hours
                else f"{mins:02d}:{secs:02d}"
            )
            snippet = " ".join(getattr(item, "text", "").split())
            if snippet:
                lines.append(f"[{ts}] {snippet}")

        full_text = "\n".join(lines).strip()
        if not full_text:
            return None, "Субтитры пустые."

        if len(full_text) > max_chars:
            half = max_chars // 2
            full_text = (
                full_text[:half]
                + "\n\n[... средняя часть длинного видео пропущена для экономии токенов ...]\n\n"
                + full_text[-half:]
            )
        return full_text, None

    except (TranscriptsDisabled, NoTranscriptFound):
        return None, "У этого видео нет доступных субтитров на нужных языках."
    except VideoUnavailable:
        return None, "Видео недоступно, удалено или закрыто настройками доступа."
    except Exception as exc:
        return None, f"Не удалось получить субтитры с YouTube: {exc}"
