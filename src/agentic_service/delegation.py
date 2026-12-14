"""Carry a delegated staff identity from the chat request to the tool calls.

The service's API key proves *the agent* is calling. It says nothing about *who
for*, and before this module every tool call to ticket-masala arrived as a fixed
``system`` principal with role ``System``: one credential, every citizen's
tickets, and nothing in the audit trail naming the person who asked (AI-03).

The staff proxy in ticket-masala now mints a short-lived, signed token per chat
request and sends it in ``X-Agent-Delegation``. That token is the only thing this
service may forward — it holds no signing key and cannot mint one, so it cannot
claim to be a subject that never asked it.

The value travels in a :class:`contextvars.ContextVar` rather than through every
tool signature: a request gets its own asyncio task, so the binding is per request
by construction and the 14 tools stay unchanged. ``scripts`` that call the ticket
API outside a request (the event consumer) simply have no token, which is the
truth: nobody asked.
"""

from __future__ import annotations

from contextvars import ContextVar

HEADER_NAME = "X-Agent-Delegation"

_delegation_token: ContextVar[str | None] = ContextVar("agent_delegation_token", default=None)


def set_delegation_token(token: str | None) -> None:
    """Bind (or clear) the token for the current request."""
    _delegation_token.set(token or None)


def current_delegation_token() -> str | None:
    """The token bound to the current request, if any."""
    return _delegation_token.get()


def delegation_headers() -> dict[str, str]:
    """Headers to send upstream. Empty when no staff member is behind the call."""
    token = current_delegation_token()
    return {HEADER_NAME: token} if token else {}
