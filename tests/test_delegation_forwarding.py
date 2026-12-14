"""The REST ticket routes must forward the caller's identity, not shed it (VULN-77).

AI-03 made the agent speak *for* a person instead of as a shared ``system``
principal. It did that by binding a delegation token per request and forwarding
it on outbound calls — but only the chat, thread and approval handlers bound it.
Every other route that reaches ticket-masala (``/tickets``, ``/tickets/{id}``,
``/tickets/{id}/resolve``, ``/customers/{email}/context``) forwarded nothing, so
the ticket API answered them as a bare ``Service`` principal, which it refuses
with 403. The routes were unreachable by the staff member they serve, and the
unit suite could not see it because it stubs the client.

These tests drive the real FastAPI app and assert on what the service layer
actually sees in ``current_delegation_token()`` — the value the outbound httpx
hook reads. Asserting on the request headers instead would be asserting the
test's own input.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from agentic_service.api import app
from agentic_service.config import get_settings
from agentic_service.delegation import HEADER_NAME
from agentic_service.service import GaramaticService

TOKEN = "v1.cGF5bG9hZA.c2lnbmF0dXJl"


@pytest_asyncio.fixture
async def api_client(monkeypatch, mock_ticket_client, mock_odoo_client, mock_mq_publisher):
    """Real app, stubbed service, configured key — as the request path sees it."""
    monkeypatch.setenv("API_KEY", "test-api-key")
    get_settings.cache_clear()
    service = GaramaticService(mock_ticket_client, mock_odoo_client, mock_mq_publisher)
    app.state.service = service
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Authorization": "Bearer test-api-key"},
    ) as client:
        yield client
    app.state.service = None
    get_settings.cache_clear()


def _record_token(mock_ticket_client):
    """Capture the delegation token in force whenever the service is entered."""
    from agentic_service.delegation import current_delegation_token

    seen: list[str | None] = []

    async def record(*_args, **_kwargs):
        seen.append(current_delegation_token())
        return []

    mock_ticket_client.list_tickets = AsyncMock(side_effect=record)
    mock_ticket_client.get_ticket = AsyncMock(side_effect=record)
    mock_ticket_client.resolve_ticket = AsyncMock(side_effect=record)
    return seen


@pytest.mark.asyncio
class TestDelegationForwarding:
    async def test_list_tickets_forwards_the_caller(self, api_client, mock_ticket_client):
        seen = _record_token(mock_ticket_client)

        response = await api_client.get(
            "/tickets?limit=1", headers={HEADER_NAME: TOKEN}
        )

        assert response.status_code == 200
        assert seen == [TOKEN], "list_tickets reached ticket-masala without the caller's identity"

    async def test_get_ticket_forwards_the_caller(self, api_client, mock_ticket_client):
        seen = _record_token(mock_ticket_client)

        await api_client.get("/tickets/T-1", headers={HEADER_NAME: TOKEN})

        assert seen and seen[0] == TOKEN

    async def test_customer_context_forwards_the_caller(self, api_client, mock_ticket_client):
        seen = _record_token(mock_ticket_client)

        await api_client.get("/customers/john@example.com/context", headers={HEADER_NAME: TOKEN})

        assert seen and seen[0] == TOKEN

    async def test_resolve_forwards_the_caller(self, api_client, mock_ticket_client):
        seen = _record_token(mock_ticket_client)

        await api_client.post(
            "/tickets/T-1/resolve",
            json={"resolution_notes": "replaced the pump"},
            headers={HEADER_NAME: TOKEN},
        )

        assert seen and seen[0] == TOKEN

    async def test_no_header_stays_anonymous(self, api_client, mock_ticket_client):
        """A key-only caller — the event consumer — must not gain an identity."""
        seen = _record_token(mock_ticket_client)

        await api_client.get("/tickets?limit=1")

        assert seen == [None], "a caller that presented no identity must not acquire one"

    async def test_a_token_does_not_leak_into_the_next_request(
        self, api_client, mock_ticket_client
    ):
        seen = _record_token(mock_ticket_client)

        await api_client.get("/tickets?limit=1", headers={HEADER_NAME: TOKEN})
        await api_client.get("/tickets?limit=1")

        assert seen == [TOKEN, None], "the bound identity survived past its request"
