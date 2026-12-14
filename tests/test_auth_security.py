"""Security regression tests for AI-06 / AI-04 / VULN-02 / VULN-06 auth & MCP hardening.

Verifies:
1. REST API fails closed (503) when API_KEY is unset.
2. /agent/* routes are no longer auth-exempt (401 without valid Bearer key).
3. MCP ApiKeyMiddleware fails closed (503) when API_KEY is unset and rejects invalid keys (401).
4. McpAdapter read_only=True registers only read-only tools.
5. CORS defaults to no wildcard origins.
6. POST /approvals/{id}/approve records X-Approver-Id.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route

from agentic_service.api import app
from agentic_service.approval import ApprovalStore
from agentic_service.config import Settings, get_settings
from agentic_service.server import ApiKeyMiddleware
from agentic_service.service import GaramaticService
from agentic_service.tools import (  # noqa: F401
    customer_tools,
    email_tools,
    invoice_tools,
    system_tools,
    ticket_tools,
)
from agentic_service.tools.adapters import McpAdapter
from agentic_service.tools.registry import get_registry


@pytest.fixture
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class TestApiAuthFailClosed:
    @pytest.mark.asyncio
    async def test_api_fails_closed_when_api_key_unset(
        self, monkeypatch, _clear_settings_cache
    ) -> None:
        monkeypatch.setenv("API_KEY", "")
        get_settings.cache_clear()
        app.state.service = GaramaticService(AsyncMock(), None, None)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.get("/tickets/T-123")
                assert resp.status_code == 503
                agent_resp = await client.get("/agent/threads")
                assert agent_resp.status_code == 503
        finally:
            app.state.service = None

    @pytest.mark.asyncio
    async def test_agent_routes_require_bearer_key(
        self, monkeypatch, _clear_settings_cache
    ) -> None:
        monkeypatch.setenv("API_KEY", "super-secret-key")
        get_settings.cache_clear()
        app.state.service = GaramaticService(AsyncMock(), None, None)
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                for method, path in (
                    ("GET", "/agent/threads"),
                    ("POST", "/agent/chat"),
                    ("DELETE", "/agent/threads/t-1"),
                ):
                    no_key = await client.request(method, path)
                    assert no_key.status_code == 401
                    wrong_key = await client.request(
                        method, path, headers={"Authorization": "Bearer wrong"}
                    )
                    assert wrong_key.status_code == 401
        finally:
            app.state.service = None

    @pytest.mark.asyncio
    async def test_approve_endpoint_records_the_delegated_subject(
        self, monkeypatch, _clear_settings_cache
    ) -> None:
        """The approver is a person, not a header (T-06).

        This test used to assert the opposite: that a caller could name the
        approver in ``X-Approver-Id``. That is the defect, so the assertion is
        inverted rather than deleted — the header is now ignored, and a caller
        with no subject is refused.
        """
        monkeypatch.setenv("API_KEY", "super-secret-key")
        get_settings.cache_clear()
        store = ApprovalStore(":memory:")
        await store.initialize()
        approval_id = await store.create_request("resolve_ticket:T-1", 1000.0)
        app.state.service = GaramaticService(AsyncMock(), None, None, approval_store=store)

        async def _subject() -> str:
            return "serge@desgoffe.gov"

        app.state.subject_resolver = _subject
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.post(
                    f"/approvals/{approval_id}/approve",
                    headers={
                        "Authorization": "Bearer super-secret-key",
                        "X-Approver-Id": "ops-lead@garamatic.example",
                    },
                )
                assert resp.status_code == 200
                assert resp.json()["approver_id"] == "serge@desgoffe.gov"

                # With no subject, the same request is refused and nothing is
                # approved: the shared key alone cannot decide for somebody.
                app.state.subject_resolver = None
                second = await store.create_request("resolve_ticket:T-2", 1000.0)
                refused = await client.post(
                    f"/approvals/{second}/approve",
                    headers={"Authorization": "Bearer super-secret-key"},
                )
                assert refused.status_code == 403
                assert (await store.get(second))["status"] == "pending"

            assert (await store.get(approval_id))["approver_id"] == "serge@desgoffe.gov"
        finally:
            app.state.service = None
            app.state.subject_resolver = None
            await store.close()


class TestMcpAuthAndReadOnlySurface:
    @pytest.mark.asyncio
    async def test_mcp_middleware_fails_closed_and_enforces_key(
        self, monkeypatch, _clear_settings_cache
    ) -> None:
        async def protected(_request):
            return JSONResponse({"ok": True})

        mcp_app = Starlette(
            routes=[Route("/mcp", protected)],
            middleware=[Middleware(ApiKeyMiddleware)],
        )

        # Unconfigured API_KEY -> 503 fail-closed
        monkeypatch.setenv("API_KEY", "")
        get_settings.cache_clear()
        async with AsyncClient(
            transport=ASGITransport(app=mcp_app), base_url="http://test"
        ) as client:
            resp = await client.get("/mcp")
            assert resp.status_code == 503

        # Configured API_KEY -> 401 on missing/wrong, 200 on valid
        monkeypatch.setenv("API_KEY", "mcp-secret")
        get_settings.cache_clear()
        async with AsyncClient(
            transport=ASGITransport(app=mcp_app), base_url="http://test"
        ) as client:
            assert (await client.get("/mcp")).status_code == 401
            assert (
                await client.get("/mcp", headers={"Authorization": "Bearer nope"})
            ).status_code == 401
            ok = await client.get("/mcp", headers={"Authorization": "Bearer mcp-secret"})
            assert ok.status_code == 200

    def test_mcp_adapter_read_only_excludes_mutating_tools(self) -> None:
        registered: list[str] = []

        class FakeMcp:
            def tool(self, *, name: str, **_kwargs):
                def decorator(fn):
                    registered.append(name)
                    return fn

                return decorator

        adapter = McpAdapter(get_registry(), FakeMcp())
        adapter.register_all(lambda _ctx: None, read_only=True)

        mutating = {
            "resolve_ticket",
            "create_ticket",
            "create_invoice",
            "post_invoice",
            "register_payment",
            "send_email",
            "request_human_approval",
            "approve_request",
        }
        assert mutating.isdisjoint(registered)
        assert {"get_ticket_status", "list_customer_tickets", "get_customer_context"} <= set(
            registered
        )

    def test_cors_defaults_to_no_wildcard(self, monkeypatch) -> None:
        monkeypatch.delenv("CORS_ORIGINS", raising=False)
        s = Settings(_env_file=None)
        assert s.cors_origin_list == []
