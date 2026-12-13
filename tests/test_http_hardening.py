"""Regression tests for the response hardening found by the live-stack DAST pass.

Three checks in `security-review/dast/http_checks.py` failed against the running
container (D-08, D-09, D-14). These tests pin the two that are observable at the
ASGI level; the third (`Server:` banner) is a uvicorn setting and is asserted from
the entry point's source, because uvicorn adds that header below the app.
"""

from __future__ import annotations

import inspect

import pytest
from httpx import ASGITransport, AsyncClient

from agentic_service.api import _safe_request_id, app, main

API_KEY = "test-key-hardening"
METRICS_TOKEN = "test-metrics-token"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    from agentic_service.config import get_settings

    monkeypatch.setenv("API_KEY", API_KEY)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _get(path: str = "/health", headers: dict | None = None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        return await c.get(path, headers=headers or {})


# ── D-14: the caller's correlation id is not trusted verbatim ───────────────


def test_hostile_request_id_is_replaced():
    assert _safe_request_id("<script>alert(1)</script>") != "<script>alert(1)</script>"


def test_newlines_in_request_id_are_replaced():
    # log forging: a CR/LF in a header value splits log records
    assert "\n" not in _safe_request_id("abc\nFAKE LOG LINE")


def test_reasonable_request_id_is_preserved():
    assert _safe_request_id("abc-123_DEF.4") == "abc-123_DEF.4"


def test_absent_request_id_is_generated():
    generated = _safe_request_id(None)
    assert generated and _safe_request_id(generated) == generated


@pytest.mark.asyncio
async def test_response_does_not_echo_a_hostile_id():
    r = await _get(headers={"X-Request-ID": "<script>alert(1)</script>"})
    echoed = r.headers.get("x-request-id", "")
    assert "<script>" not in echoed
    assert echoed  # still correlates, just not with attacker text


@pytest.mark.asyncio
async def test_response_preserves_a_safe_id():
    r = await _get(headers={"X-Request-ID": "trace-abc-123"})
    assert r.headers.get("x-request-id") == "trace-abc-123"


# ── D-08: baseline response headers ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_security_headers_present():
    r = await _get()
    expected = {
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
        "content-security-policy": "default-src 'none'; frame-ancestors 'none'",
        "referrer-policy": "no-referrer",
        "cache-control": "no-store",
    }
    for name, value in expected.items():
        assert r.headers.get(name) == value, f"missing or wrong: {name}"


@pytest.mark.asyncio
async def test_security_headers_also_on_error_responses():
    """A 401 must not be the one response without the hardening."""
    r = await _get("/tickets")  # no Authorization header
    assert r.status_code == 401
    assert r.headers.get("x-content-type-options") == "nosniff"


# ── D-09: the implementation banner ─────────────────────────────────────────


def test_server_header_disabled_at_entry_point():
    source = inspect.getsource(main)
    assert "server_header=False" in source, (
        "uvicorn will advertise 'Server: uvicorn' again; see DAST D-09"
    )


# ── D-06: docs and schema are opt-in ────────────────────────────────────────

@pytest.mark.asyncio
async def test_docs_and_schema_require_the_key():
    """Protected, not absent: an anonymous caller must not map the API (D-06).

    Removing the routes altogether also satisfies the DAST check, but then the
    scan cannot import the schema and stops being a scan. Requiring the key keeps
    both properties.
    """
    for path in ("/docs", "/openapi.json", "/redoc"):
        assert (await _get(path)).status_code == 401, f"{path} served without a key"
        r = await _get(path, headers={"Authorization": f"Bearer {API_KEY}"})
        assert r.status_code == 200, f"{path} unreachable even with the key"


# ── T-52: /metrics requires the scrape token ────────────────────────────────
#
# This replaced a peer-address gate that was meaningless behind Docker NAT: a
# request arriving through a published port always comes from the bridge
# gateway, so "is the peer RFC1918" was true for every caller on the host.

async def _get_from(path: str, client: tuple[str, int], headers: dict | None = None):
    async with AsyncClient(
        transport=ASGITransport(app=app, client=client), base_url="http://test"
    ) as c:
        return await c.get(path, headers=headers or {})


@pytest.fixture
def _metrics_token(monkeypatch):
    from agentic_service.config import get_settings

    monkeypatch.setenv("METRICS_TOKEN", METRICS_TOKEN)
    get_settings.cache_clear()
    yield METRICS_TOKEN
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_metrics_requires_the_token_even_from_a_private_peer(_metrics_token):
    """A private peer is not an identity: 401 without the credential."""
    r = await _get_from("/metrics", ("10.1.2.3", 40000))
    assert r.status_code == 401, "a private peer got metrics without a token"


@pytest.mark.asyncio
async def test_metrics_accepted_with_the_token(_metrics_token):
    r = await _get_from(
        "/metrics", ("10.1.2.3", 40000), {"Authorization": f"Bearer {METRICS_TOKEN}"}
    )
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_metrics_rejects_a_wrong_token(_metrics_token):
    r = await _get_from(
        "/metrics", ("10.1.2.3", 40000), {"Authorization": "Bearer not-the-token"}
    )
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_metrics_fails_closed_when_unconfigured(monkeypatch):
    """No token configured must refuse, not serve to everyone."""
    from agentic_service.config import get_settings

    # `delenv` is not enough: pydantic reads `.env` from the working directory,
    # and the demo stack generates one with METRICS_TOKEN in it. An empty value in
    # the environment wins over the file, which is the state this test needs.
    monkeypatch.setenv("METRICS_TOKEN", "")
    get_settings.cache_clear()
    r = await _get_from("/metrics", ("10.1.2.3", 40000))
    assert r.status_code == 503, "unconfigured scrape token served metrics anyway"
