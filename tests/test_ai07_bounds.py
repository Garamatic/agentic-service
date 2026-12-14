"""Security regression tests for AI-07 bounds & AI-09 SSE error sanitization.

Verifies:
1. Caller-supplied ``ChatRequest.model`` overrides are rejected (400) unless allowlisted.
2. ``GaramaticAgent.process`` and ``process_stream`` pass explicit ``recursion_limit``.
3. Existing checkpointer threads receive only the new ``HumanMessage`` (no duplicate
   ``SystemMessage`` accumulation).
4. ``/agent/chat/stream`` hides raw exception details when ``LOG_LEVEL`` is not DEBUG.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from agentic_service.agent import GaramaticAgent
from agentic_service.api import app
from agentic_service.config import get_settings
from agentic_service.service import GaramaticService


async def _staff_subject() -> str:
    """A resolved staff identity, standing in for the issuer's answer (AI-04)."""
    return "staff-1"


@pytest.fixture
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class TestModelOverrideAllowlist:
    @pytest.mark.asyncio
    async def test_unallowlisted_model_override_rejected(
        self, monkeypatch, _clear_settings_cache
    ) -> None:
        monkeypatch.setenv("API_KEY", "secret")
        monkeypatch.delenv("ALLOWED_LLM_MODELS", raising=False)
        get_settings.cache_clear()
        app.state.service = GaramaticService(AsyncMock(), None, None)
        app.state.subject_resolver = _staff_subject
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": "Bearer secret"},
            ) as client:
                for path in ("/agent/chat", "/agent/chat/stream"):
                    resp = await client.post(
                        path,
                        json={"message": "hello", "model": "openai/gpt-4o"},
                    )
                    assert resp.status_code == 400
                    assert "not allowed" in resp.text.lower()
        finally:
            app.state.service = None
            app.state.subject_resolver = None


class TestRecursionLimitAndSystemMessage:
    @pytest.mark.asyncio
    async def test_process_sets_recursion_limit_and_avoids_duplicate_system_message(
        self, monkeypatch, _clear_settings_cache
    ) -> None:
        monkeypatch.setenv("AGENT_RECURSION_LIMIT", "5")
        get_settings.cache_clear()

        fake_graph = AsyncMock()
        fake_graph.aget_state.return_value = SimpleNamespace(
            values={"messages": [SystemMessage(content="sys"), HumanMessage(content="hi")]}
        )
        fake_graph.ainvoke.return_value = {"messages": [AIMessage(content="ok")]}

        agent = GaramaticAgent(service=AsyncMock(), thread_id="t-1")
        agent._agent = fake_graph

        result = await agent.process("follow up")
        assert result == "ok"

        call_args = fake_graph.ainvoke.call_args
        sent_messages = call_args.args[0]["messages"]
        assert len(sent_messages) == 1
        assert isinstance(sent_messages[0], HumanMessage)
        assert call_args.kwargs["config"]["recursion_limit"] == 5

    @pytest.mark.asyncio
    async def test_process_stream_sets_recursion_limit_and_avoids_duplicate_system_message(
        self, monkeypatch, _clear_settings_cache
    ) -> None:
        monkeypatch.setenv("AGENT_RECURSION_LIMIT", "4")
        get_settings.cache_clear()

        captured: dict[str, object] = {}

        class FakeGraph:
            async def aget_state(self, _config):
                return SimpleNamespace(
                    values={"messages": [SystemMessage(content="sys"), HumanMessage(content="hi")]}
                )

            async def astream(self, payload, *, config):
                captured["messages"] = payload["messages"]
                captured["config"] = config
                yield {"agent": {"messages": [AIMessage(content="streamed")]}}

        agent = GaramaticAgent(service=AsyncMock(), thread_id="t-2")
        agent._agent = FakeGraph()

        events = [ev async for ev in agent.process_stream("next turn")]
        assert any(ev["type"] == "done" and ev["response"] == "streamed" for ev in events)
        sent_messages = captured["messages"]
        assert isinstance(sent_messages, list)
        assert len(sent_messages) == 1
        assert isinstance(sent_messages[0], HumanMessage)
        assert captured["config"]["recursion_limit"] == 4  # type: ignore[index]


class TestSseErrorSanitization:
    @pytest.mark.asyncio
    async def test_stream_does_not_leak_raw_exception_details(
        self, monkeypatch, _clear_settings_cache
    ) -> None:
        monkeypatch.setenv("API_KEY", "secret")
        monkeypatch.setenv("LLM_PROVIDER", "llamacpp")
        monkeypatch.setenv("LLM_BASE_URL", "http://localhost:8080/v1")
        monkeypatch.setenv("LOG_LEVEL", "INFO")
        get_settings.cache_clear()

        class FailingAgent:
            _model = ""

            async def process_stream(self, _msg):
                raise RuntimeError("secret-internal-dsn-password")
                yield  # pragma: no cover

        app.state.service = GaramaticService(AsyncMock(), None, None)
        app.state.subject_resolver = _staff_subject
        # Threads are scoped by the verified subject (AI-04), so the cache key is
        # the scoped id rather than the client-chosen one.
        app.state.agent_cache = {"staff-1:t-err": FailingAgent()}
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": "Bearer secret"},
            ) as client:
                resp = await client.post(
                    "/agent/chat/stream",
                    json={"message": "hi", "thread_id": "t-err"},
                )
                assert resp.status_code == 200
                assert "secret-internal-dsn-password" not in resp.text
                assert "Agent failed" in resp.text
        finally:
            app.state.service = None
            app.state.agent_cache = {}
            app.state.subject_resolver = None
