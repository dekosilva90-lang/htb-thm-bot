"""SQLite storage for linked users and scrape results."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    discord_id  INTEGER PRIMARY KEY,
    htb_username TEXT,
    thm_username TEXT,
    created_at  TEXT NOT NULL,
    htb_badges_json TEXT DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS stats_cache (
    platform   TEXT NOT NULL,
    username   TEXT NOT NULL,
    data_json  TEXT NOT NULL,
    fetched_at REAL NOT NULL,
    PRIMARY KEY (platform, username)
);

CREATE INDEX IF NOT EXISTS idx_stats_cache_fetched_at
    ON stats_cache (fetched_at);
"""

_PLATFORM_COLUMNS = {"htb": "htb_username", "thm": "thm_username"}


class Database:
    """Small synchronous SQLite wrapper.

    Calls are fast enough for an event loop, and a lock keeps the shared
    connection safe if a caller ever moves work to a thread.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.path,
            check_same_thread=False,
            timeout=30,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ users
    def get_user(self, discord_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT discord_id, htb_username, thm_username, created_at "
                "FROM users WHERE discord_id = ?",
                (int(discord_id),),
            ).fetchone()
        return dict(row) if row else None

    def upsert_link(self, discord_id: int, platform: str, username: str) -> None:
        column = _column_for(platform)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock, self._conn:
            self._conn.execute(
                f"""
                INSERT INTO users (discord_id, {column}, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(discord_id) DO UPDATE SET
                    {column} = excluded.{column}
                """,
                (int(discord_id), username, now),
            )

    def unlink(self, discord_id: int, platform: str) -> bool:
        column = _column_for(platform)
        with self._lock, self._conn:
            cur = self._conn.execute(
                f"""
                UPDATE users
                   SET {column} = NULL
                 WHERE discord_id = ?
                   AND {column} IS NOT NULL
                """,
                (int(discord_id),),
            )
        return cur.rowcount > 0

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT discord_id, htb_username, thm_username, created_at "
                "FROM users ORDER BY created_at ASC, discord_id ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ cache
    def get_cache(self, platform: str, username: str) -> tuple[dict[str, Any], float] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT data_json, fetched_at FROM stats_cache "
                "WHERE platform = ? AND username = ?",
                (platform, username),
            ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["data_json"])
        except (TypeError, ValueError):
            return None
        return data, float(row["fetched_at"])

    def set_cache(
        self,
        platform: str,
        username: str,
        data: dict[str, Any],
        fetched_at: float,
    ) -> None:
        payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO stats_cache (platform, username, data_json, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(platform, username) DO UPDATE SET
                    data_json = excluded.data_json,
                    fetched_at = excluded.fetched_at
                """,
                (platform, username, payload, float(fetched_at)),
            )

    def delete_cache(self, platform: str, username: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM stats_cache WHERE platform = ? AND username = ?",
                (platform, username),
            )

    def prune_cache(self, older_than: float) -> int:
        """Drop cache rows older than a timestamp. Returns rows removed."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM stats_cache WHERE fetched_at < ?",
                (float(older_than),),
            )
        return cur.rowcount

    def set_htb_badges(self, discord_id: int, badges: list[str]) -> None:
        """Store the last-known awarded-badge list for a user."""
        payload = json.dumps(badges, ensure_ascii=False)
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE users
                   SET htb_badges_json = ?
                 WHERE discord_id = ?
                """,
                (payload, int(discord_id)),
            )

    def get_htb_badges(self, discord_id: int) -> list[str]:
        """Return the last-known awarded-badge list for a user."""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT htb_badges_json FROM users WHERE discord_id = ?",
                (int(discord_id),),
            ).fetchone()
        if row is None:
            return []
        try:
            return json.loads(row[0]) or []
        except (json.JSONDecodeError, TypeError):
            return []


def _column_for(platform: str) -> str:
    try:
        return _PLATFORM_COLUMNS[platform.lower()]
    except KeyError as exc:
        raise ValueError(f"Unknown platform: {platform!r}") from exc


_db: Database | None = None


def configure(path: str | Path | None = None) -> Database:
    """Create (or replace) the process-wide database instance."""
    global _db
    _db = Database(path or config.DB_PATH)
    return _db


def get_db() -> Database:
    if _db is None:
        return configure()
    return _db
