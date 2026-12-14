"""Every tool call leaves a record, with the person it was made for (T-14).

An approval workflow whose actions cannot be attributed afterwards is only half
a control: an invoice paid because a doctored ticket asked for it looks exactly
like one a staff member asked for.

These tests drive ``_arun_one``, not ``_run_one``, because that is the path
LangGraph takes when the agent streams — and a first version of this class
overrode the *sync* method with an out-of-date signature, so it was never called
at all. ``test_both_overrides_match_the_installed_signature`` is the check that
would have caught it: an override that does not match is dead code that reads
like a control.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest
import structlog
from langchain_core.messages import ToolMessage
from langgraph.prebuilt import ToolNode

from agentic_service.agent import SafeToolNode
from agentic_service.delegation import set_delegation_token, set_subject


@pytest.fixture(autouse=True)
def _clean_identity():
    set_delegation_token(None)
    set_subject(None)
    yield
    set_delegation_token(None)
    set_subject(None)


def _call(name: str = "get_ticket") -> dict:
    return {
        "name": name,
        "args": {"ticket_id": "T-1", "email": "citizen@example.be"},
        "id": "call-1",
    }


def _runtime() -> SimpleNamespace:
    return SimpleNamespace(config={"configurable": {"thread_id": "serge:web-1"}})


def _records(logs) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "agent.tool_call"]


class TestWiring:
    def test_both_overrides_match_the_installed_signature(self) -> None:
        # LangGraph calls _arun_one(call, input_type, tool_runtime) on the async
        # path. An override written against (call, config) is simply not called,
        # which is silent — the class looks protected and is not.
        for method in ("_run_one", "_arun_one"):
            ours = inspect.signature(getattr(SafeToolNode, method))
            theirs = inspect.signature(getattr(ToolNode, method))
            assert list(ours.parameters) == list(theirs.parameters), (
                f"{method} does not match ToolNode's signature; the override is dead code"
            )


class TestAsyncPath:
    @pytest.mark.asyncio
    async def test_a_successful_call_records_who_made_it(self, monkeypatch) -> None:
        async def fake(self, call, input_type, tool_runtime):
            return ToolMessage(content="ok", name=call.get("name", ""), tool_call_id="call-1")

        monkeypatch.setattr(ToolNode, "_arun_one", fake)
        set_subject("serge@desgoffe.gov")

        with structlog.testing.capture_logs() as logs:
            node = SafeToolNode([])
            await node._arun_one(_call(), "auto", _runtime())

        entry = _records(logs)[0]
        assert entry["tool"] == "get_ticket"
        assert entry["subject"] == "serge@desgoffe.gov"
        assert entry["thread_id"] == "serge:web-1"
        assert entry["outcome"] == "ok"
        assert entry["duration_ms"] >= 0

    @pytest.mark.asyncio
    async def test_argument_names_are_recorded_but_not_their_values(self, monkeypatch) -> None:
        # The values carry citizen data; the shape of the call is what the audit
        # needs. A change that logged the values would leak them into the log
        # pipeline, and this test is where that fails.
        async def fake(self, call, input_type, tool_runtime):
            return ToolMessage(content="ok", name="x")

        monkeypatch.setattr(ToolNode, "_arun_one", fake)
        set_subject("serge@desgoffe.gov")

        with structlog.testing.capture_logs() as logs:
            node = SafeToolNode([])
            await node._arun_one(_call(), "auto", _runtime())

        entry = _records(logs)[0]
        assert entry["arg_keys"] == ["email", "ticket_id"]
        assert "citizen@example.be" not in str(entry)

    @pytest.mark.asyncio
    async def test_a_failing_call_is_recorded_and_still_returns_a_message(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def boom(self, call, input_type, tool_runtime):
            raise ValueError("model invented a field")

        monkeypatch.setattr(ToolNode, "_arun_one", boom)
        set_subject("serge@desgoffe.gov")

        with structlog.testing.capture_logs() as logs:
            node = SafeToolNode([])
            result = await node._arun_one(_call(), "auto", _runtime())

        entry = _records(logs)[0]
        assert entry["outcome"] == "failed"
        assert entry["error"] == "ValueError"
        # The model still gets a message it can retry from.
        assert isinstance(result, ToolMessage)
        assert "Tool call failed" in result.content

    @pytest.mark.asyncio
    async def test_a_call_with_no_subject_says_so_rather_than_guessing(self, monkeypatch) -> None:
        async def fake(self, call, input_type, tool_runtime):
            return ToolMessage(content="ok", name="x")

        monkeypatch.setattr(ToolNode, "_arun_one", fake)

        with structlog.testing.capture_logs() as logs:
            node = SafeToolNode([])
            await node._arun_one(_call(), "auto", _runtime())

        assert _records(logs)[0]["subject"] == ""


class TestSyncPath:
    def test_the_sync_override_also_records_and_catches(self, monkeypatch) -> None:
        def boom(self, call, input_type, tool_runtime):
            raise RuntimeError("sync path failure")

        monkeypatch.setattr(ToolNode, "_run_one", boom)
        set_subject("serge@desgoffe.gov")

        with structlog.testing.capture_logs() as logs:
            node = SafeToolNode([])
            result = node._run_one(_call(), "auto", _runtime())

        entry = _records(logs)[0]
        assert entry["outcome"] == "failed"
        assert entry["error"] == "RuntimeError"
        assert isinstance(result, ToolMessage)
