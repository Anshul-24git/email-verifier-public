import sqlite3
from datetime import datetime, timezone


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS provider_state (
            provider_id TEXT PRIMARY KEY,
            monthly_limit INTEGER NOT NULL,
            stop_at INTEGER NOT NULL,
            used INTEGER NOT NULL DEFAULT 0,
            cycle_key TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS verification_cache (
            provider_id TEXT NOT NULL,
            email TEXT NOT NULL,
            status TEXT NOT NULL,
            result TEXT NOT NULL,
            score INTEGER,
            decision TEXT NOT NULL,
            checked_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            PRIMARY KEY (provider_id, email)
        )
        """
    )
    conn.commit()
