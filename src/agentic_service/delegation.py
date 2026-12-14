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

import httpx

HEADER_NAME = "X-Agent-Delegation"

#: Separator between the subject and the client's own thread id. A client id
#: containing it is refused, so one subject's threads can never be addressed by
#: another.
SCOPE_SEPARATOR = ":"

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


def scoped_thread_id(subject: str, thread_id: str) -> str:
    """Namespace a client-chosen thread id under the subject that owns it.

    Before this, the thread id was whatever the browser sent: ``web-a1b2`` for
    every staff member alike, and the LangGraph checkpointer keys conversation
    history on that id alone. Two people who picked the same id shared one
    conversation, so one could read — and keep steering — the other's chat
    (AI-04). Prefixing the verified subject makes the namespace unforgeable,
    because the subject comes from the issuer, not from the request body.
    """
    return f"{subject}{SCOPE_SEPARATOR}{thread_id}"


def client_thread_id(subject: str, scoped: str) -> str:
    """Recover the caller-facing id from a scoped one."""
    prefix = f"{subject}{SCOPE_SEPARATOR}"
    return scoped[len(prefix):] if scoped.startswith(prefix) else scoped


class InvalidThreadIdError(ValueError):
    """The client's thread id contains the scope separator."""


def validate_thread_id(thread_id: str) -> str:
    """Refuse a client thread id that could impersonate a scope prefix."""
    if not thread_id or SCOPE_SEPARATOR in thread_id:
        raise InvalidThreadIdError(
            f"thread_id must be non-empty and must not contain {SCOPE_SEPARATOR!r}"
        )
    return thread_id


# ----------------------------------------------------------------------
# Resolving the subject
# ----------------------------------------------------------------------
#
# This service holds no signing key, so it cannot read the token it forwards.
# It asks the issuer instead. The call is cached per token because one chat
# request makes many tool calls and the answer cannot change within a token's
# 15-minute life; the cache is keyed by the whole token, so it can never answer
# for a different one.

_MAX_CACHED_SUBJECTS = 256
_identity_cache: dict[str, str] = {}


def reset_identity_cache() -> None:
    """Drop cached identities. Used by tests and on configuration changes."""
    _identity_cache.clear()


async def _ask_issuer(token: str) -> str | None:
    """Ask ticket-masala who this token is for, or ``None`` if it refuses."""
    from .config import get_settings

    settings = get_settings()
    url = f"{settings.ticket_api_url.rstrip('/')}/api/v1/agent/identity"

    async with httpx.AsyncClient(timeout=settings.client_timeout) as client:
        response = await client.get(
            url,
            headers={HEADER_NAME: token, "Authorization": f"Bearer {settings.ticket_api_key}"},
        )

    if response.status_code != 200:
        return None

    subject = response.json().get("subject")
    return subject if isinstance(subject, str) and subject else None


async def resolve_subject() -> str | None:
    """The staff member behind the current request, or ``None``.

    ``None`` means nobody asked — a key-only caller, or a background job. Callers
    must treat that as "no identity", never as "every identity".
    """
    token = current_delegation_token()
    if not token:
        return None

    cached = _identity_cache.get(token)
    if cached is not None:
        return cached

    subject = await _ask_issuer(token)
    if subject is not None:
        if len(_identity_cache) >= _MAX_CACHED_SUBJECTS:
            _identity_cache.clear()
        _identity_cache[token] = subject
    return subject
