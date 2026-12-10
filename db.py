import os
import json
from datetime import datetime
from sqlalchemy import create_engine, text
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore

# Render иногда отдаёт postgres:// вместо postgresql:// — приводим к стандарту SQLAlchemy
RAW_DB_URL = os.environ.get("DATABASE_URL", "")
if RAW_DB_URL.startswith("postgres://"):
    DATABASE_URL = RAW_DB_URL.replace("postgres://", "postgresql://", 1)
else:
    DATABASE_URL = RAW_DB_URL

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,  # автоматически переподключается, если Neon усыпил неактивное соединение
    pool_recycle=300,
)


def init_db():
    """Создаёт таблицы для истории чата и досье проекта при старте бота."""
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
            CREATE TABLE IF NOT EXISTS project_dossier (
                project_key VARCHAR(50) PRIMARY KEY,
                data JSONB NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """))


def create_persistent_scheduler(timezone="Europe/Kyiv"):
    """Возвращает APScheduler, который хранит все задачи в PostgreSQL."""
    jobstores = {
        "default": SQLAlchemyJobStore(engine=engine)
    }
    job_defaults = {
        "coalesce": True,        # если сервер спал/перезагружался, не спамить пропущенными копиями
        "misfire_grace_time": 3600  # выполнить задачу, если рестарт занял меньше часа
    }
    scheduler = BackgroundScheduler(
        jobstores=jobstores,
        job_defaults=job_defaults,
        timezone=timezone
    )
    return scheduler


# --- Методы для истории общения ---

def save_message(chat_id: int, role: str, content: str):
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO chat_messages (chat_id, role, content) VALUES (:chat_id, :role, :content)"),
            {"chat_id": chat_id, "role": role, "content": content}
        )


def get_recent_messages(chat_id: int, limit: int = 20) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT role, content FROM (
                    SELECT role, content, created_at
                    FROM chat_messages
                    WHERE chat_id = :chat_id
                    ORDER BY created_at DESC
                    LIMIT :limit
                ) sub
                ORDER BY created_at ASC
            """),
            {"chat_id": chat_id, "limit": limit}
        ).fetchall()
    return [{"role": r[0], "content": r[1]} for r in rows]


def search_chat_history(chat_id: int, keyword: str, limit: int = 10) -> list[dict]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("""
                SELECT role, content, created_at
                FROM chat_messages
                WHERE chat_id = :chat_id AND content ILIKE :pattern
                ORDER BY created_at DESC
                LIMIT :limit
            """),
            {"chat_id": chat_id, "pattern": f"%{keyword}%", "limit": limit}
        ).fetchall()
    return [
        {"role": r[0], "content": r[1], "date": r[2].strftime("%Y-%m-%d %H:%M")}
        for r in rows
    ]


# --- Методы для досье Кевина ---

def load_dossier(project_key: str = "kevin") -> dict:
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT data FROM project_dossier WHERE project_key = :key"),
            {"key": project_key}
        ).fetchone()
    if row and row[0]:
        return row[0] if isinstance(row[0], dict) else json.loads(row[0])
    return {}


def save_dossier(data: dict, project_key: str = "kevin"):
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO project_dossier (project_key, data, updated_at)
                VALUES (:key, CAST(:data AS JSONB), :now)
                ON CONFLICT (project_key)
                DO UPDATE SET data = CAST(:data AS JSONB), updated_at = :now
            """),
            {"key": project_key, "data": json.dumps(data, ensure_ascii=False), "now": datetime.utcnow()}
        )
