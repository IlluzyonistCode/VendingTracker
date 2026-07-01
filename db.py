import aiosqlite
import logging
from pathlib import Path

log = logging.getLogger(__name__)

DB_PATH = Path(__file__).resolve().parent / 'db'

DEFAULT_CHECK_INTERVAL = 300
MIN_CHECK_INTERVAL = 60
MAX_CHECK_INTERVAL = 3600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    max_user_id    INTEGER PRIMARY KEY,
    email          TEXT NOT NULL,
    password       TEXT NOT NULL,
    bearer_token   TEXT,
    check_interval INTEGER NOT NULL DEFAULT 300,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


async def init_db():
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(_SCHEMA)
        await conn.commit()

    log.info('Database initialized at %s', DB_PATH)

async def upsert_credentials(max_user_id, email, password):
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            """
            INSERT INTO users (max_user_id, email, password)
            VALUES (?, ?, ?)
            ON CONFLICT(max_user_id) DO UPDATE SET
                email = excluded.email,
                password = excluded.password,
                bearer_token = NULL,
                updated_at = datetime('now')
            """,
            (max_user_id, email, password)
        )
        await conn.commit()

async def set_bearer_token(max_user_id, token):
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE users SET bearer_token = ?, updated_at = datetime('now') WHERE max_user_id = ?",
            (token, max_user_id)
        )
        await conn.commit()

async def set_check_interval(max_user_id, seconds):
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute(
            "UPDATE users SET check_interval = ?, updated_at = datetime('now') WHERE max_user_id = ?",
            (seconds, max_user_id)
        )
        await conn.commit()

async def get_user(max_user_id):
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row

        cursor = await conn.execute(
            'SELECT * FROM users WHERE max_user_id = ?',
            (max_user_id,)
        )
        row = await cursor.fetchone()

        return dict(row) if row else None

async def get_all_users():
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row

        cursor = await conn.execute('SELECT * FROM users')
        rows = await cursor.fetchall()

        return [dict(row) for row in rows]

async def delete_user(max_user_id):
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute('DELETE FROM users WHERE max_user_id = ?', (max_user_id,))
        await conn.commit()
