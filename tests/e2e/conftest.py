"""E2E test fixtures.

Uses real service with fake in-memory clients to test full workflows
end-to-end through the API and MCP layers.
"""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from agentic_service.api import app as fastapi_app
from agentic_service.service import GaramaticService

# Add project root to path so tests.fakes can be imported
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from tests.fakes import FakeMQ, FakeOdooClient, FakeTicketClient


@pytest.fixture
def fake_ticket_client():
    """Create a fresh FakeTicketClient for each test."""
    return FakeTicketClient()


@pytest.fixture
def fake_odoo_client():
    """Create a fresh FakeOdooClient for each test."""
    return FakeOdooClient()


@pytest.fixture
def fake_mq():
    """Create a fresh FakeMQ for each test."""
    return FakeMQ()


@pytest_asyncio.fixture
async def e2e_service(fake_ticket_client, fake_odoo_client, fake_mq):
    """Create a GaramaticService backed by fake clients."""
    from agentic_service.approval import ApprovalStore
    store = ApprovalStore(db_path=":memory:")
    await store.initialize()
    return GaramaticService(fake_ticket_client, fake_odoo_client, fake_mq, approval_store=store)


E2E_API_KEY = "e2e-test-key"
E2E_STAFF_SUBJECT = "e2e-staff@desgoffe.gov"


@pytest_asyncio.fixture
async def api_client(e2e_service, monkeypatch):
    """Create an authenticated FastAPI test client with a fake-backed service.

    The API fails closed without API_KEY, so tests configure one and send it.
    """
    from agentic_service.config import get_settings

    monkeypatch.setenv("API_KEY", E2E_API_KEY)
    get_settings.cache_clear()
    fastapi_app.state.service = e2e_service

    # A human decision needs a human: /approvals/* takes the approver from the
    # delegated subject (T-06). A staff session would supply one; these end-to-end
    # tests are about the approval flow, so the subject is pinned here rather than
    # every call carrying a token. `test_approval_identity.py` covers the identity
    # property itself.
    async def _staff_subject() -> str:
        return E2E_STAFF_SUBJECT

    fastapi_app.state.subject_resolver = _staff_subject
    transport = ASGITransport(app=fastapi_app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Authorization": f"Bearer {E2E_API_KEY}"},
    ) as client:
        yield client
    fastapi_app.state.subject_resolver = None
    get_settings.cache_clear()


@pytest_asyncio.fixture
async def mcp_client(e2e_service):
    """Create an MCP client context for testing MCP tools.

    Returns a context object that wraps the MCP tool functions with
    a fake Context that has the service injected.
    """
    from fastmcp import Context

    ctx = MagicMock(spec=Context)
    ctx.request_context = MagicMock()
    ctx.request_context.lifespan_context = {"service": e2e_service}
    ctx.info = AsyncMock()
    return ctx
