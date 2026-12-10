import json
import os
from datetime import datetime, timezone

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import create_engine, text

RAW_DB_URL = os.environ.get("DATABASE_URL", "").strip()
if RAW_DB_URL.startswith("postgres://"):
    DATABASE_URL = RAW_DB_URL.replace("postgres://", "postgresql+psycopg2://", 1)
elif RAW_DB_URL.startswith("postgresql://"):
    DATABASE_URL = RAW_DB_URL.replace("postgresql://", "postgresql+psycopg2://", 1)
else:
    DATABASE_URL = RAW_DB_URL

engine = None
if DATABASE_URL:
    engine = create_engine(
        DATABASE_URL,
        pool_pre_ping=True,  # переподключается, если Neon усыпил неактивную сессию
        pool_recycle=300,
    )

DEFAULT_KEVIN_DOSSIER = {
    "character": {
        "name": "Кевин (Kevin)",
        "age": 24,
        "role": "Главный герой 14-серийного визуального проекта (Fanvue, аудитория Tier-1)",
        "appearance": {
            "face_and_hair": "Уточнить/дополнить: черты лица, причёска, цвет глаз, щетина/борода",
            "physique": "Атлетическое/подтянутое телосложение (фиксируется для консистентности)",
            "style": "Базовый гардероб, цветовая палитра, характерные аксессуары",
            "consistency_tokens": "Ключевые триггер-слова/описание для генерации в ComfyUI/Flux/LoRA"
        },
        "personality": {
            "traits": ["харизматичный", "уверенный", "с лёгкой загадочностью"],
            "speech_style": "Естественный, притягательный тон без клише",
            "boundaries": "18+ эстетика строго в рамках правил площадки Fanvue"
        }
    },
    "episodes": {
        str(i): {
            "number": i,
            "title": f"Серия {i}",
            "status": "planned",
            "synopsis": "",
            "location_and_outfit": "",
            "visual_prompts": [],
            "notes": ""
        }
        for i in range(1, 15)
    },
    "learned_rules": [
        "Сохранять строгую визуальную консистентность лица, причёски и телосложения Кевина во всех 14 сериях.",
        "Учитывать модерационные ограничения Fanvue при составлении визуальных промптов и описаний."
    ]
}


def is_db_enabled() -> bool:
    return engine is not None


def init_db() -> bool:
    """Создаёт таблицы в PostgreSQL и инициализирует стартовое досье Кевина."""
    if not engine:
        return False

    with engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS chat_messages (
                id SERIAL PRIMARY KEY,
                chat_id BIGINT NOT NULL,
                role VARCHAR(20) NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """))
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_id
            ON chat_messages (chat_id, created_at DESC);
        """))
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS daily_digests (
                job_id VARCHAR(120) PRIMARY KEY,
                chat_id BIGINT NOT NULL,
                topic TEXT NOT NULL,
                time_hm VARCHAR(10) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """))
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS project_dossier (
                project_key VARCHAR(50) PRIMARY KEY,
                data JSONB NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """))

    existing = load_dossier("kevin")
    if not existing:
        save_dossier(DEFAULT_KEVIN_DOSSIER, "kevin")

    return True


def create_persistent_scheduler(tz) -> BackgroundScheduler:
    """Создаёт APScheduler с хранением задач в PostgreSQL (или в памяти, если БД не задана)."""
    job_defaults = {
        "coalesce": True,
        "misfire_grace_time": 3600,
    }
    if engine:
        jobstores = {"default": SQLAlchemyJobStore(engine=engine)}
        return BackgroundScheduler(
            jobstores=jobstores,
            job_defaults=job_defaults,
            timezone=tz,
        )
    return BackgroundScheduler(job_defaults=job_defaults, timezone=tz)


# === ИСТОРИЯ СООБЩЕНИЙ ===

def save_chat_message(chat_id: int, role: str, content: str) -> None:
    if not engine or not content:
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO chat_messages (chat_id, role, content)"
                " VALUES (:chat_id, :role, :content)"
            ),
            {"chat_id": chat_id, "role": role, "content": content[:8000]},
        )


def get_recent_chat_messages(chat_id: int, limit: int = 16) -> list[dict[str, str]]:
    if not engine:
        return []
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT role, content FROM (
                    SELECT role, content, created_at
                    FROM chat_messages
                    WHERE chat_id = :chat_id
                    ORDER BY created_at DESC, id DESC
                    LIMIT :limit
                ) sub
                ORDER BY created_at ASC
            """),
            {"chat_id": chat_id, "limit": limit},
        ).fetchall()
    return [{"role": r[0], "text": r[1]} for r in rows]


def search_chat_messages(chat_id: int, keyword: str, limit: int = 10) -> list[dict]:
    if not engine or not keyword:
        return []
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT role, content, created_at
                FROM chat_messages
                WHERE chat_id = :chat_id AND content ILIKE :pattern
                ORDER BY created_at DESC
                LIMIT :limit
            """),
            {"chat_id": chat_id, "pattern": f"%{keyword}%", "limit": limit},
        ).fetchall()
    return [
        {
            "role": r[0],
            "content": r[1],
            "date": r[2].strftime("%Y-%m-%d %H:%M") if r[2] else "",
        }
        for r in rows
    ]


def clear_chat_messages(chat_id: int) -> None:
    if not engine:
        return
    with engine.begin() as conn:
        conn.execute(
            text("DELETE FROM chat_messages WHERE chat_id = :chat_id"),
            {"chat_id": chat_id},
        )


# === ЕЖЕДНЕВНЫЕ РАССЫЛКИ ===

def load_all_digests() -> dict[str, dict]:
    if not engine:
        return {}
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT job_id, chat_id, topic, time_hm FROM daily_digests")
        ).fetchall()
    return {
        r[0]: {"chat_id": int(r[1]), "topic": r[2], "time_hm": r[3]}
        for r in rows
    }


def upsert_digest(job_id: str, chat_id: int, topic: str, time_hm: str) -> None:
    if not engine:
        return
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO daily_digests (job_id, chat_id, topic, time_hm)
                VALUES (:job_id, :chat_id, :topic, :time_hm)
                ON CONFLICT (job_id)
                DO UPDATE SET chat_id = :chat_id, topic = :topic, time_hm = :time_hm
            """),
            {
                "job_id": job_id,
                "chat_id": chat_id,
                "topic": topic,
                "time_hm": time_hm,
            },
        )


def delete_digest(job_id: str) -> None:
    if not engine:
        return
    with engine.begin() as conn:
        conn.execute(
            text("DELETE FROM daily_digests WHERE job_id = :job_id"),
            {"job_id": job_id},
        )


# === ДОСЬЕ ПРОЕКТА КЕВИНА ===

def load_dossier(project_key: str = "kevin") -> dict:
    if not engine:
        return {}
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT data FROM project_dossier WHERE project_key = :key"),
            {"key": project_key},
        ).fetchone()
    if row and row[0]:
        return row[0] if isinstance(row[0], dict) else json.loads(row[0])
    return {}


def save_dossier(data: dict, project_key: str = "kevin") -> None:
    if not engine:
        return
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO project_dossier (project_key, data, updated_at)
                VALUES (:key, CAST(:data AS JSONB), :now)
                ON CONFLICT (project_key)
                DO UPDATE SET data = CAST(:data AS JSONB), updated_at = :now
            """),
            {
                "key": project_key,
                "data": json.dumps(data, ensure_ascii=False),
                "now": now_utc,
            },
        )
