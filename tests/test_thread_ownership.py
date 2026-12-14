"""Threads belong to a person, not to a name the browser picked (AI-04).

Before this, a conversation was identified solely by the id in the request body.
The chat page generates ``web-<8 random chars>`` for everybody, so two staff
members could pick the same id, share the LangGraph checkpoint, and read — and
keep steering — each other's chat; ``GET /agent/threads`` listed every thread on
the instance to anyone holding the shared key.

The fix has two halves, and both are asserted here:

* the subject comes from the issuer, never from the request body, and a caller
  without one is refused rather than defaulted to "everyone";
* every thread key is ``subject:client_id``, so one subject cannot even name
  another's thread.
"""

from __future__ import annotations

import sqlite3
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from agentic_service.api import app
from agentic_service.config import get_settings
from agentic_service.delegation import (
    InvalidThreadIdError,
    client_thread_id,
    scoped_thread_id,
    validate_thread_id,
)
from agentic_service.service import GaramaticService
from agentic_service.thread_store import ThreadStore


# ----------------------------------------------------------------------
# The scoping primitive
# ----------------------------------------------------------------------


class TestScoping:
    def test_two_subjects_with_the_same_client_id_get_different_keys(self) -> None:
        assert scoped_thread_id("alice", "web-1") != scoped_thread_id("bob", "web-1")

    def test_the_client_id_survives_a_round_trip(self) -> None:
        scoped = scoped_thread_id("alice", "web-1")
        assert client_thread_id("alice", scoped) == "web-1"

    def test_a_client_id_cannot_forge_a_scope_prefix(self) -> None:
        # Otherwise a caller could supply "bob:web-1" and be scoped somewhere
        # it does not own.
        with pytest.raises(InvalidThreadIdError):
            validate_thread_id("bob:web-1")

    def test_empty_thread_id_is_refused(self) -> None:
        with pytest.raises(InvalidThreadIdError):
            validate_thread_id("")


# ----------------------------------------------------------------------
# The store
# ----------------------------------------------------------------------


class TestThreadStoreOwnership:
    @pytest_asyncio.fixture
    async def store(self, tmp_path):
        return ThreadStore(str(tmp_path / "threads.db"))

    @pytest.mark.asyncio
    async def test_one_subject_lists_only_their_own_threads(self, store) -> None:
        await store.upsert(scoped_thread_id("alice", "web-1"), title="Alice", owner="alice")
        await store.upsert(scoped_thread_id("bob", "web-1"), title="Bob", owner="bob")

        alice_threads = await store.list_threads(owner="alice")

        assert [t["title"] for t in alice_threads] == ["Alice"]
        # The caller sees back the id it sent, not the scoped internal key.
        assert alice_threads[0]["thread_id"] == "web-1"

    @pytest.mark.asyncio
    async def test_the_same_client_id_does_not_share_a_row(self, store) -> None:
        await store.upsert(scoped_thread_id("alice", "web-1"), title="Alice", owner="alice")
        await store.upsert(scoped_thread_id("bob", "web-1"), title="Bob", owner="bob")

        row_a = await store.get_thread(scoped_thread_id("alice", "web-1"))
        row_b = await store.get_thread(scoped_thread_id("bob", "web-1"))

        assert row_a is not None and row_a["title"] == "Alice"
        assert row_b is not None and row_b["title"] == "Bob"

    @pytest.mark.asyncio
    async def test_a_write_cannot_take_over_another_subjects_thread(self, store) -> None:
        # Bob writes to a key that looks like Alice's scoped id. The owner column
        # is set at creation and never updated, so the row stays Alice's.
        await store.upsert(scoped_thread_id("alice", "web-1"), title="Alice", owner="alice")
        await store.upsert(scoped_thread_id("alice", "web-1"), title="Hijack", owner="bob")

        assert len(await store.list_threads(owner="alice")) == 1
        assert await store.list_threads(owner="bob") == []

    @pytest.mark.asyncio
    async def test_unowned_threads_are_invisible_to_everyone(self, store) -> None:
        # Rows written before AI-04 carry no owner. They belong to nobody, which
        # is better than belonging to whoever asks first.
        await store.upsert("legacy-thread", title="Legacy", owner="")

        assert await store.list_threads(owner="alice") == []
        assert await store.list_threads(owner="bob") == []

    @pytest.mark.asyncio
    async def test_an_old_database_is_migrated_in_place(self, tmp_path) -> None:
        db_path = tmp_path / "old.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE thread_metadata (
                thread_id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT 'New conversation',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                message_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute("INSERT INTO thread_metadata VALUES ('legacy', 'Old', 1.0, 1.0, 0)")
        conn.commit()
        conn.close()

        store = ThreadStore(str(db_path))
        await store.upsert(scoped_thread_id("alice", "web-1"), title="New", owner="alice")

        conn = sqlite3.connect(db_path)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(thread_metadata)")}
        conn.close()

        assert {"owner", "client_thread_id"} <= columns
        assert [t["title"] for t in await store.list_threads(owner="alice")] == ["New"]
        assert await store.list_threads(owner="") == []


# ----------------------------------------------------------------------
# The endpoints
# ----------------------------------------------------------------------


def _subject(value: str | None):
    async def resolver() -> str | None:
        return value

    return resolver


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "secret")
    get_settings.cache_clear()
    app.state.service = GaramaticService(AsyncMock(), None, None)
    app.state.agent_cache = {}
    app.state.thread_store = ThreadStore(str(tmp_path / "api-threads.db"))
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer secret"},
        ) as http:
            yield http
    finally:
        app.state.service = None
        app.state.agent_cache = {}
        app.state.subject_resolver = None
        get_settings.cache_clear()


class TestThreadEndpoints:
    @pytest.mark.asyncio
    async def test_listing_without_a_subject_is_refused(self, client) -> None:
        app.state.subject_resolver = _subject(None)

        resp = await client.get("/agent/threads")

        assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_reading_another_subjects_thread_is_not_found(self, client) -> None:
        await app.state.thread_store.upsert(
            scoped_thread_id("alice", "web-1"), title="Alice", owner="alice"
        )
        app.state.subject_resolver = _subject("bob")

        resp = await client.get("/agent/threads/web-1")

        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_deleting_another_subjects_thread_is_not_found(self, client) -> None:
        await app.state.thread_store.upsert(
            scoped_thread_id("alice", "web-1"), title="Alice", owner="alice"
        )
        app.state.subject_resolver = _subject("bob")

        resp = await client.delete("/agent/threads/web-1")

        assert resp.status_code == 404
        # And Alice still has it: a refusal must not be a partial delete.
        app.state.subject_resolver = _subject("alice")
        assert (await client.get("/agent/threads/web-1")).status_code == 200

    @pytest.mark.asyncio
    async def test_the_owner_can_read_and_delete_their_own_thread(self, client) -> None:
        await app.state.thread_store.upsert(
            scoped_thread_id("alice", "web-1"), title="Alice", owner="alice"
        )
        app.state.subject_resolver = _subject("alice")

        assert (await client.get("/agent/threads/web-1")).status_code == 200
        assert (await client.delete("/agent/threads/web-1")).status_code == 200

    @pytest.mark.asyncio
    async def test_a_thread_id_with_a_separator_is_refused(self, client) -> None:
        app.state.subject_resolver = _subject("alice")

        resp = await client.get("/agent/threads/bob%3Aweb-1")

        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_chat_without_a_subject_is_refused(self, client) -> None:
        app.state.subject_resolver = _subject(None)

        resp = await client.post("/agent/chat", json={"message": "hello", "thread_id": "web-1"})

        assert resp.status_code == 403
