"""Who approved a payment, and who rejected it (T-06).

The endpoint used to read ``X-Approver-Id`` from the request and fall back to
``api-operator`` when it was missing. Any key holder could therefore approve a
payment and sign a colleague's name to it, and the audit row would look
authoritative — a repudiation bug wearing a record's clothes.

The approver is now the subject the delegation token names, and a caller without
one is refused: a human decision needs a human.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from agentic_service.api import app
from agentic_service.approval import ApprovalStore
from agentic_service.config import get_settings
from agentic_service.service import GaramaticService


def _subject(value: str | None):
    async def resolver() -> str | None:
        return value

    return resolver


@pytest_asyncio.fixture
async def client(monkeypatch):
    monkeypatch.setenv("API_KEY", "secret")
    get_settings.cache_clear()

    store = ApprovalStore(":memory:")
    await store.initialize()
    app.state.service = GaramaticService(AsyncMock(), None, None, approval_store=store)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer secret"},
        ) as http:
            http.store = store  # type: ignore[attr-defined]
            yield http
    finally:
        await store.close()
        app.state.service = None
        app.state.subject_resolver = None
        get_settings.cache_clear()


class TestApproverIdentity:
    @pytest.mark.asyncio
    async def test_approving_without_a_person_is_refused(self, client) -> None:
        store = client.store  # type: ignore[attr-defined]
        approval_id = await store.create_request("create_invoice:T-1", 400.0)
        app.state.subject_resolver = _subject(None)

        resp = await client.post(f"/approvals/{approval_id}/approve")

        assert resp.status_code == 403
        # And the request is untouched: a refusal must not be a half-approval.
        row = await store.get(approval_id)
        assert row["status"] == "pending"
        assert row["approver_id"] is None

    @pytest.mark.asyncio
    async def test_the_header_cannot_name_the_approver(self, client) -> None:
        store = client.store  # type: ignore[attr-defined]
        approval_id = await store.create_request("create_invoice:T-1", 400.0)
        app.state.subject_resolver = _subject("serge@desgoffe.gov")

        resp = await client.post(
            f"/approvals/{approval_id}/approve",
            headers={"X-Approver-Id": "someone-else@desgoffe.gov"},
        )

        assert resp.status_code == 200
        assert resp.json()["approver_id"] == "serge@desgoffe.gov"
        row = await store.get(approval_id)
        assert row["approver_id"] == "serge@desgoffe.gov"

    @pytest.mark.asyncio
    async def test_rejecting_records_who_rejected(self, client) -> None:
        store = client.store  # type: ignore[attr-defined]
        approval_id = await store.create_request("create_invoice:T-2", 900.0)
        app.state.subject_resolver = _subject("gustave@desgoffe.gov")

        resp = await client.post(f"/approvals/{approval_id}/reject")

        assert resp.status_code == 200
        assert resp.json()["rejected_by"] == "gustave@desgoffe.gov"
        row = await store.get(approval_id)
        assert row["status"] == "rejected"
        assert row["rejected_by"] == "gustave@desgoffe.gov"

    @pytest.mark.asyncio
    async def test_rejecting_without_a_person_is_refused(self, client) -> None:
        store = client.store  # type: ignore[attr-defined]
        approval_id = await store.create_request("create_invoice:T-2", 900.0)
        app.state.subject_resolver = _subject(None)

        resp = await client.post(f"/approvals/{approval_id}/reject")

        assert resp.status_code == 403
        row = await store.get(approval_id)
        assert row["status"] == "pending"
