"""Intelligent Agent for Garamatic using LangGraph.

Provides an autonomous agent that can:
- Plan multi-step workflows
- Use tools with reasoning
- Maintain conversation memory
- Request human approval for sensitive actions

Usage:
    async with create_service() as service:
        agent = GaramaticAgent(service=service)
        response = await agent.process("How many tickets does alice@example.com have?")
"""

import asyncio
import contextlib
import os
import time
from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal

import structlog
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from typing_extensions import TypedDict

from .agent_toolkit import AgentToolkit
from .config import get_settings
from .delegation import current_subject
from .egress import assert_egress_allowed, is_third_party, redact_messages
from .llm_adapter import build_llm
from .service import GaramaticService, create_service

logger = structlog.get_logger()


# ------------------------------------------------------------------
# Agent state
# ------------------------------------------------------------------


class AgentState(TypedDict):
    """State maintained across agent invocations."""

    messages: Annotated[list[Any], add_messages]


# ------------------------------------------------------------------
# Tool factory — now delegates to AgentToolkit
# ------------------------------------------------------------------


def create_tools(service: GaramaticService) -> list[Any]:
    """Create LangGraph tools bound to a service instance."""
    return AgentToolkit(service).get_tools()


# ------------------------------------------------------------------
# System prompt
# ------------------------------------------------------------------


def _build_system_prompt() -> str:
    """Build the system prompt with the current approval threshold."""
    threshold = get_settings().approval_threshold
    return f"""You are Garamatic AI, an intelligent assistant for customer support and billing.

Your capabilities:
1. Look up tickets and customer information
2. Resolve tickets and create invoices when appropriate
3. Get customer context across all services
4. Request human approval for sensitive actions (amounts > €{threshold:.2f})

Guidelines:
- Always verify customer identity before making changes
- Explain your reasoning when taking actions
- Use resolve_ticket_with_invoice only when explicitly requested or when work is clearly billable
- Request approval for invoices over €{threshold:.2f}
- Be helpful but cautious with customer data

When calling tools:
- ALWAYS use the exact field names specified in the tool schema
- NEVER use generic field names like "data" or "ctx" — those are NOT valid fields
- NEVER combine multiple fields into a single string
- ALWAYS provide valid JSON with ALL required fields present
- NEVER include the "ctx" parameter — it is provided by the framework automatically
- Example: for create_ticket, pass "title", "description", "customer_email", "customer_name" and "priority" as separate fields

When asked about a customer:
1. Get their summary first
2. Look at recent tickets
3. Check outstanding balance
4. Provide helpful context

When resolving tickets:
1. Verify the ticket exists and is open
2. Get ticket details
3. If billable work was done, use resolve_ticket_with_invoice
4. Confirm the action taken
"""


_system_prompt = _build_system_prompt()


# ------------------------------------------------------------------
# Checkpointer
# ------------------------------------------------------------------


async def _get_checkpointer() -> BaseCheckpointSaver[Any]:
    """Get appropriate checkpoint saver based on configuration.

    Uses SQLite persistence if AGENT_DB_PATH is set (production),
    otherwise falls back to in-memory storage (development).
    """
    import aiosqlite

    db_path = os.getenv("AGENT_DB_PATH", "").strip()

    if db_path:
        from pathlib import Path

        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        logger.info("agent.using_persistent_storage", db_path=db_path)
        conn = await aiosqlite.connect(db_path)
        return AsyncSqliteSaver(conn)
    else:
        logger.info("agent.using_in_memory_storage")
        return MemorySaver()


# ------------------------------------------------------------------
# Agent graph factory
# ------------------------------------------------------------------


class SafeToolNode(ToolNode):
    """ToolNode that records every call and survives a malformed request.

    Two jobs, both of which have to sit here because this is the single path a
    tool call takes:

    * **Record it.** Before this, a successful tool call left nothing behind, so
      an action taken because a doctored ticket asked for it looked exactly like
      one a staff member asked for — a repudiation gap in the middle of an
      approval workflow (T-14). The record names the delegated subject, the
      tool, the argument *names* (never their values: those carry citizen data)
      and the outcome.
    * **Catch it.** Small models emit invalid JSON and invented field names. A
      failed call returns a ``ToolMessage`` the model can retry from instead of
      ending the conversation with a stack trace.

    Both overrides carry the parent's signature on purpose: LangGraph calls
    ``_arun_one(call, input_type, tool_runtime)`` from the async path this agent
    actually uses. An override written against the older ``(call, config)``
    signature is never called — it did not raise, it simply did nothing, and the
    malformed-call protection that had been "in place" was dead code until this
    was measured against the installed library.
    """

    @staticmethod
    def _thread_id(tool_runtime: Any) -> str:
        config = getattr(tool_runtime, "config", None) or {}
        return (config.get("configurable") or {}).get("thread_id", "")

    def _audit(
        self,
        call: dict[str, Any],
        thread_id: str,
        started: float,
        outcome: str,
        error: str = "",
    ) -> None:
        logger.info(
            "agent.tool_call",
            tool=call.get("name", "unknown"),
            subject=current_subject() or "",
            thread_id=thread_id,
            outcome=outcome,
            arg_keys=sorted((call.get("args") or {}).keys()),
            error=error,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
        )

    @staticmethod
    def _failure(call: dict[str, Any], error_msg: str) -> ToolMessage:
        return ToolMessage(
            content=(
                f"Tool call failed: {error_msg}. "
                "Please use the exact field names defined in the tool schema. "
                "Do NOT pass 'ctx' or 'data' as fields."
            ),
            name=call.get("name", "unknown"),
            tool_call_id=call.get("id", "unknown"),
        )

    def _run_one(self, call, input_type, tool_runtime):  # type: ignore[no-untyped-def]
        started = time.perf_counter()
        thread_id = self._thread_id(tool_runtime)
        try:
            result = super()._run_one(call, input_type, tool_runtime)
        except Exception as e:
            self._audit(call, thread_id, started, "failed", type(e).__name__)
            return self._failure(call, str(e))

        self._audit(call, thread_id, started, "ok")
        return result

    async def _arun_one(self, call, input_type, tool_runtime):  # type: ignore[no-untyped-def]
        started = time.perf_counter()
        thread_id = self._thread_id(tool_runtime)
        try:
            result = await super()._arun_one(call, input_type, tool_runtime)
        except Exception as e:
            self._audit(call, thread_id, started, "failed", type(e).__name__)
            return self._failure(call, str(e))

        self._audit(call, thread_id, started, "ok")
        return result


def create_agent(
    service: GaramaticService,
    checkpointer: BaseCheckpointSaver[Any],
    model_name: str = "",
) -> Any:
    """Create and configure the LangGraph agent.

    Args:
        service: The business-logic service that tools call.
        checkpointer: Checkpoint saver for persisting conversation state.
        model_name: Optional model name override.
    """
    tools = create_tools(service)
    tool_node = SafeToolNode(tools)

    def should_continue(state: AgentState) -> Literal["tools", "__end__"]:
        """Determine if we should continue to tools or end."""
        messages = state["messages"]
        last_message = messages[-1]

        if hasattr(last_message, "tool_calls") and last_message.tool_calls:
            return "tools"
        return "__end__"

    config = get_settings()
    assert_egress_allowed(config)
    model = build_llm(config, model_override=model_name)
    model_with_tools = model.bind_tools(tools)

    # T-22: everything the model sees passes through this node, so a third-party
    # provider is given a minimised copy while the checkpoint keeps the real
    # record for our own audit trail.
    minimise_egress = is_third_party(config) and config.redact_pii_for_third_party

    def _outbound(messages: list[Any]) -> list[Any]:
        return redact_messages(messages) if minimise_egress else messages

    def call_model(state: AgentState) -> dict[str, Any]:
        """Call the LLM with current state."""
        messages = state["messages"]
        response = model_with_tools.invoke(_outbound(messages))
        return {"messages": [response]}

    workflow = StateGraph(AgentState)
    workflow.add_node("agent", call_model)
    workflow.add_node("tools", tool_node)
    workflow.add_edge(START, "agent")
    workflow.add_conditional_edges(
        "agent",
        should_continue,
        {"tools": "tools", END: END},
    )
    workflow.add_edge("tools", "agent")

    return workflow.compile(checkpointer=checkpointer)


# ------------------------------------------------------------------
# High-level agent class
# ------------------------------------------------------------------


class GaramaticAgent:
    """High-level interface to the Garamatic AI Agent.

    Supports persistent conversation state via SQLite (production)
    or in-memory storage (development).
    """

    def __init__(
        self,
        service: GaramaticService,
        thread_id: str | None = None,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
        model: str | None = None,
    ) -> None:
        """Initialize agent with a service and optional thread_id.

        Args:
            service: The business-logic service that tools call.
            thread_id: Unique identifier for conversation thread.
            checkpointer: Optional custom checkpoint saver. Uses environment
                         config if not provided. Caller is responsible for cleanup.
            model: Optional model name override for this agent instance.
        """
        self._service = service
        self.thread_id = thread_id or "garamatic-session"
        self.config = {"configurable": {"thread_id": self.thread_id}}
        self._checkpointer = checkpointer
        self._owns_checkpointer = checkpointer is None
        self._agent: Any | None = None
        self._model = model

    async def _get_agent(self) -> Any:
        """Lazy initialization of the agent (async)."""
        if self._agent is None:
            if self._checkpointer is None:
                self._checkpointer = await _get_checkpointer()
            self._agent = create_agent(
                service=self._service,
                checkpointer=self._checkpointer,
                model_name=self._model or "",
            )
        return self._agent

    async def process(self, message: str) -> str:
        """Process a user message and return the response."""
        agent = await self._get_agent()

        state = await agent.aget_state(self.config)
        existing = state.values.get("messages", []) if state.values else []
        if existing:
            messages: list[Any] = [HumanMessage(content=message)]
        else:
            messages = [
                SystemMessage(content=_build_system_prompt()),
                HumanMessage(content=message),
            ]

        invoke_config = {
            **self.config,
            "recursion_limit": get_settings().agent_recursion_limit,
        }
        result = await agent.ainvoke(
            {"messages": messages},
            config=invoke_config,
        )

        for msg in reversed(result["messages"]):
            if isinstance(msg, AIMessage):
                content = msg.content
                if isinstance(content, list):
                    return str(content)
                return content or ""

        return "No response generated"

    async def process_stream(self, message: str) -> AsyncIterator[dict[str, Any]]:
        """Process a user message and yield streaming events.

        Yields dicts with keys:
            - type: "tool_call" | "tool_result" | "content" | "done"
            - tool: str (for tool_call / tool_result)
            - text: str (for content)
            - response: str (for done)
            - thread_id: str (for done)
        """
        agent = await self._get_agent()

        state = await agent.aget_state(self.config)
        existing = state.values.get("messages", []) if state.values else []
        if existing:
            messages: list[Any] = [HumanMessage(content=message)]
        else:
            messages = [
                SystemMessage(content=_build_system_prompt()),
                HumanMessage(content=message),
            ]

        full_response = ""
        seen_tools: set[str] = set()
        invoke_config = {
            **self.config,
            "recursion_limit": get_settings().agent_recursion_limit,
        }

        async for event in agent.astream(
            {"messages": messages},
            config=invoke_config,
        ):
            for node_name, node_data in event.items():
                if node_name == "agent":
                    msg = node_data["messages"][-1]
                    if isinstance(msg, AIMessage):
                        if msg.tool_calls:
                            for tc in msg.tool_calls:
                                tool_name = tc.get("name", "unknown")
                                if tool_name not in seen_tools:
                                    seen_tools.add(tool_name)
                                    yield {
                                        "type": "tool_call",
                                        "tool": tool_name,
                                        "args": tc.get("args", {}),
                                    }
                        elif msg.content:
                            content = msg.content
                            if isinstance(content, list):
                                content = str(content)
                            full_response = content
                            yield {
                                "type": "content",
                                "text": content,
                            }

                elif node_name == "tools":
                    msg = node_data["messages"][-1]
                    if hasattr(msg, "name") and msg.name:
                        yield {
                            "type": "tool_result",
                            "tool": msg.name,
                            "result": msg.content,
                        }

        yield {
            "type": "done",
            "thread_id": self.thread_id,
            "response": full_response,
        }

    async def get_state(self) -> dict[str, Any]:
        """Get current conversation state."""
        agent = await self._get_agent()
        state = await agent.aget_state(self.config)
        messages = state.values.get("messages", []) if state.values else []
        return {
            "thread_id": self.thread_id,
            "message_count": len(messages),
            "last_message": messages[-1].content if messages else None,
        }

    async def close(self) -> None:
        """Cleanup resources including checkpointer connections."""
        if self._agent is not None:
            self._agent = None

        if self._owns_checkpointer and self._checkpointer is not None:
            with contextlib.suppress(Exception):
                if hasattr(self._checkpointer, "close"):
                    await self._checkpointer.close()
                elif getattr(self._checkpointer, "conn", None):
                    await self._checkpointer.conn.close()  # type: ignore[attr-defined]
            self._checkpointer = None

    async def run_conversation(self) -> None:
        """Run interactive conversation loop."""
        print("🤖 Garamatic AI Agent")
        print("Type 'quit' to exit\n")

        while True:
            try:
                user_input = await asyncio.to_thread(input, "You: ")
                user_input = user_input.strip()

                if user_input.lower() in ("quit", "exit", "bye"):
                    print("Goodbye! 👋")
                    break

                if not user_input:
                    continue

                response = await self.process(user_input)
                print(f"\nAI: {response}\n")

            except KeyboardInterrupt:
                print("\nGoodbye! 👋")
                break
            except EOFError:
                print("\nGoodbye! 👋")
                break
            except Exception as e:
                logger.error("agent.conversation_error", error=str(e))
                print(f"Error: {str(e)}\n")


# ------------------------------------------------------------------
# CLI entry point
# ------------------------------------------------------------------


async def main_async() -> None:
    """Async main entry point."""
    service = await create_service()
    agent = None
    try:
        agent = GaramaticAgent(service=service)
        await agent.run_conversation()
    finally:
        if agent:
            await agent.close()
        await service.close()


def main() -> None:
    """Run the AI Agent."""
    from .llm_adapter import validate_llm_config

    config = get_settings()
    try:
        validate_llm_config(config)
    except ValueError as e:
        print(f"⚠️  Warning: {e}")
        print("Set OPENAI_API_KEY or LLM_BASE_URL / LLM_PROVIDER.")
        return

    asyncio.run(main_async())


if __name__ == "__main__":
    main()
