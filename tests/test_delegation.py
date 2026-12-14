"""Tests for per-request staff delegation on agent tool calls (AI-03).

The property: a tool call carries the identity of the staff member whose chat
started it, and a call with no staff member behind it carries nothing — so the
ticket API can tell them apart and refuse the second where a user identity is
required.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from agentic_service.clients import TicketClient
from agentic_service.delegation import (
    HEADER_NAME,
    current_delegation_token,
    delegation_headers,
    set_delegation_token,
)


@pytest.fixture(autouse=True)
def _clear_token():
    """Each test starts with no delegation, as a fresh request would."""
    set_delegation_token(None)
    yield
    set_delegation_token(None)


def _recording_client() -> tuple[TicketClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    client = TicketClient(
        "http://ticket-api.example.com", transport=httpx.MockTransport(handler)
    )
    return client, seen


class TestDelegationContext:
    def test_no_token_by_default(self):
        assert current_delegation_token() is None
        assert delegation_headers() == {}

    def test_token_is_carried(self):
        set_delegation_token("v1.abc.def")

        assert current_delegation_token() == "v1.abc.def"
        assert delegation_headers() == {HEADER_NAME: "v1.abc.def"}

    def test_empty_string_clears(self):
        set_delegation_token("v1.abc.def")
        set_delegation_token("")

        assert delegation_headers() == {}

    def test_binding_does_not_leak_to_a_concurrent_task(self):
        """Two chats on one worker must not see each other's identity."""
        set_delegation_token("alice")

        async def other_request() -> str | None:
            set_delegation_token("bob")
            await asyncio.sleep(0)
            return current_delegation_token()

        seen = asyncio.run(other_request())

        assert seen == "bob"
        assert current_delegation_token() == "alice"


class TestTicketClientForwarding:
    @pytest.mark.asyncio
    async def test_forwards_the_token_on_every_call(self):
        set_delegation_token("v1.payload.signature")
        client, seen = _recording_client()

        await client.list_tickets()
        await client.get_ticket("00000000-0000-0000-0000-000000000001")

        assert len(seen) == 2
        assert all(r.headers[HEADER_NAME] == "v1.payload.signature" for r in seen)

    @pytest.mark.asyncio
    async def test_forwards_nothing_without_a_staff_member(self):
        client, seen = _recording_client()

        await client.list_tickets()

        assert len(seen) == 1
        assert HEADER_NAME not in seen[0].headers

    @pytest.mark.asyncio
    async def test_the_api_key_and_the_delegation_are_separate_headers(self):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=[])

        set_delegation_token("v1.payload.signature")
        client = TicketClient(
            "http://ticket-api.example.com",
            api_key="shared-key",
            transport=httpx.MockTransport(handler),
        )

        await client.list_tickets()

        assert seen[0].headers["Authorization"] == "Bearer shared-key"
        assert seen[0].headers[HEADER_NAME] == "v1.payload.signature"


class TestHealthProbe:
    """The probe asks the dependency's own liveness route."""

    @staticmethod
    def _service(exc: Exception | None, seen: list[httpx.Request] | None = None):
        from agentic_service.services.facade import GaramaticService

        def handler(request: httpx.Request) -> httpx.Response:
            if seen is not None:
                seen.append(request)
            if exc is not None:
                raise exc
            return httpx.Response(200, json={"status": "Healthy"})

        client = TicketClient(
            "http://ticket-api.example.com",
            api_key="shared-key",
            transport=httpx.MockTransport(handler),
        )
        return GaramaticService(ticket_client=client, odoo_client=None, mq_publisher=None)

    @staticmethod
    def _status_error(code: int) -> Exception:
        request = httpx.Request("GET", "http://ticket-api.example.com/health")
        return httpx.HTTPStatusError(
            "boom", request=request, response=httpx.Response(code, request=request)
        )

    @pytest.mark.asyncio
    async def test_the_probe_is_the_liveness_route_not_a_business_call(self):
        """A probe on a business endpoint fails by design for the service principal.

        The earlier version asked "may this credential list every ticket", which
        AI-03 refuses, so a healthy deployment logged an error every five seconds.
        This assertion is what fails if the probe is ever moved back.
        """
        seen: list[httpx.Request] = []
        health = await self._service(None, seen).health_check()

        assert health.services["ticket_api"] == "connected"
        assert str(seen[0].url) == "http://ticket-api.example.com/health"
        assert "/api/v1" not in str(seen[0].url)

    @pytest.mark.asyncio
    async def test_a_server_error_is_reported(self):
        health = await self._service(self._status_error(500)).health_check()

        assert health.services["ticket_api"] == "error: HTTP 500"

    @pytest.mark.asyncio
    async def test_an_unreachable_api_is_reported(self):
        health = await self._service(httpx.ConnectError("no route")).health_check()

        assert health.services["ticket_api"] == "error: unreachable"
