"""Thread metadata storage for conversation history.

Stores thread titles, timestamps, and message counts alongside
the LangGraph checkpoint database. This lets us list and manage
conversations without parsing checkpoint blobs.
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

import aiosqlite

from .delegation import SCOPE_SEPARATOR


class ThreadStore:
    """SQLite-backed thread metadata store.

    Creates a `thread_metadata` table in the same database as the
    LangGraph checkpointer. Used to list, label, and delete threads.
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._initialized = False

    async def _ensure_table(self) -> None:
        """Create the thread_metadata table if it doesn't exist."""
        if self._initialized:
            return
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS thread_metadata (
                    thread_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL DEFAULT '',
                    client_thread_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT 'New conversation',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    message_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            # Databases created before AI-04 have no owner column. Add it, and
            # leave old rows with an empty owner: an unowned thread belongs to
            # nobody, so it disappears from every list rather than becoming
            # readable by whoever asks first.
            cursor = await db.execute("PRAGMA table_info(thread_metadata)")
            columns = {row[1] for row in await cursor.fetchall()}
            if "owner" not in columns:
                await db.execute(
                    "ALTER TABLE thread_metadata ADD COLUMN owner TEXT NOT NULL DEFAULT ''"
                )
            if "client_thread_id" not in columns:
                await db.execute(
                    "ALTER TABLE thread_metadata "
                    "ADD COLUMN client_thread_id TEXT NOT NULL DEFAULT ''"
                )
            await db.commit()
        self._initialized = True

    async def upsert(
        self,
        thread_id: str,
        title: str | None = None,
        message_count: int | None = None,
        owner: str = "",
        client_thread_id: str = "",
    ) -> None:
        """Insert or update a thread's metadata.

        ``thread_id`` is the scoped id (``subject:client_id``); ``owner`` and
        ``client_thread_id`` are stored so a list can be filtered per subject and
        a caller gets back the id it sent. The owner is never taken from the
        update: a row's owner is whatever it was created with, so a second
        subject cannot claim a thread by writing to it.
        """
        await self._ensure_table()
        if not client_thread_id:
            prefix = f"{owner}{SCOPE_SEPARATOR}" if owner else ""
            client_thread_id = (
                thread_id[len(prefix):]
                if prefix and thread_id.startswith(prefix)
                else thread_id
            )
        now = time.time()
        async with aiosqlite.connect(self._db_path) as db:
            await db.execute(
                """
                INSERT INTO thread_metadata (
                    thread_id, owner, client_thread_id, title, created_at,
                    updated_at, message_count
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_id) DO UPDATE SET
                    title = COALESCE(excluded.title, thread_metadata.title),
                    updated_at = excluded.updated_at,
                    message_count = COALESCE(excluded.message_count, thread_metadata.message_count)
                """,
                (
                    thread_id,
                    owner,
                    client_thread_id or thread_id,
                    title or "New conversation",
                    now,
                    now,
                    message_count or 0,
                ),
            )
            await db.commit()

    async def list_threads(
        self, limit: int = 50, offset: int = 0, owner: str | None = None
    ) -> list[dict[str, Any]]:
        """List threads ordered by most recent activity.

        ``owner`` filters to one subject's threads. ``None`` lists everything,
        which no request path does — it exists for maintenance and tests.
        """
        await self._ensure_table()
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            if owner is None:
                cursor = await db.execute(
                    """
                    SELECT thread_id, owner, client_thread_id, title, created_at,
                           updated_at, message_count
                    FROM thread_metadata
                    ORDER BY updated_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (limit, offset),
                )
            else:
                cursor = await db.execute(
                    """
                    SELECT thread_id, owner, client_thread_id, title, created_at,
                           updated_at, message_count
                    FROM thread_metadata
                    WHERE owner = ? AND owner <> ''
                    ORDER BY updated_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (owner, limit, offset),
                )
            rows = await cursor.fetchall()
            return [
                {
                    "thread_id": r["client_thread_id"] or r["thread_id"],
                    "title": r["title"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                    "message_count": r["message_count"],
                }
                for r in rows
            ]

    async def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        """Get a single thread's metadata."""
        await self._ensure_table()
        async with aiosqlite.connect(self._db_path) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM thread_metadata WHERE thread_id = ?",
                (thread_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            return {
                "thread_id": row["thread_id"],
                "title": row["title"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "message_count": row["message_count"],
            }

    async def delete_thread(self, thread_id: str) -> bool:
        """Delete a thread's metadata. Returns True if deleted."""
        await self._ensure_table()
        async with aiosqlite.connect(self._db_path) as db:
            cursor = await db.execute(
                "DELETE FROM thread_metadata WHERE thread_id = ?",
                (thread_id,),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def update_title(self, thread_id: str, title: str) -> bool:
        """Update a thread's title."""
        await self._ensure_table()
        async with aiosqlite.connect(self._db_path) as db:
            cursor = await db.execute(
                "UPDATE thread_metadata SET title = ?, updated_at = ? WHERE thread_id = ?",
                (title, time.time(), thread_id),
            )
            await db.commit()
            return cursor.rowcount > 0

    async def get_messages(self, thread_id: str) -> list[dict[str, Any]]:
        """Extract messages from the LangGraph checkpoint for a thread.

        This reads the checkpoint blob directly — it's a best-effort
        operation that may break if LangGraph changes its format.
        """
        await self._ensure_table()
        try:
            async with aiosqlite.connect(self._db_path) as db:
                db.row_factory = aiosqlite.Row
                cursor = await db.execute(
                    """
                    SELECT checkpoint
                    FROM checkpoints
                    WHERE thread_id = ?
                    ORDER BY checkpoint_id DESC
                    LIMIT 1
                    """,
                    (thread_id,),
                )
                row = await cursor.fetchone()
        except sqlite3.OperationalError:
            # No checkpoint table yet, or one from a schema this code does not
            # know. The thread exists with no messages so far — which is a real
            # state (metadata written, stream aborted), not an error.
            return []
        if row is None:
            return []

        try:
            checkpoint = json.loads(row["checkpoint"])
            # LangGraph checkpoint format: {"channel_values": {"messages": [...]}}
            channel_values = checkpoint.get("channel_values", {})
            messages = channel_values.get("messages", [])
            result = []
            for msg in messages:
                if isinstance(msg, dict):
                    role = "user" if msg.get("type") == "human" else (
                        "agent" if msg.get("type") == "ai" else "system"
                    )
                    content = msg.get("content", "")
                    if isinstance(content, list):
                        content = str(content)
                    # Skip system messages and empty tool calls
                    if role == "system" or not content:
                        continue
                    result.append({
                        "role": role,
                        "content": content,
                    })
                elif isinstance(msg, list) and len(msg) >= 2:
                    # Tuple format: [type, content]
                    role = "user" if msg[0] == "human" else (
                        "agent" if msg[0] == "ai" else "system"
                    )
                    if role == "system" or not msg[1]:
                        continue
                    result.append({"role": role, "content": msg[1]})
            return result
        except Exception:
            return []
