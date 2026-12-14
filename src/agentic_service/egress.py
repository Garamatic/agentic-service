"""Egress control for ticket and customer data (T-22).

The agent puts ticket prose, customer names, addresses and identifiers into the
model's context. When the model runs on infrastructure we do not control
(`openai`, `openrouter`), that context leaves the platform. Two controls live
here, and both are deliberately fail-closed:

* :func:`assert_egress_allowed` refuses a third-party provider unless the
  operator has acknowledged it with ``ALLOW_THIRD_PARTY_LLM=1``. Silently
  sending citizen data to a processor nobody signed a DPA with is the defect;
  an explicit opt-in makes it a decision with a name attached.
* :func:`redact_messages` minimises what actually goes out — email addresses,
  phone numbers and IBANs are replaced when the provider is third-party.

Local providers (`llamacpp`, `ollama`) are unaffected: the model runs in the
same trust boundary as the data, so redaction would only degrade answers.
"""

from __future__ import annotations

import re
from typing import Any

#: Inference runs on someone else's infrastructure.
THIRD_PARTY_PROVIDERS = frozenset({"openai", "openrouter"})

#: Inference runs inside the deployment.
LOCAL_PROVIDERS = frozenset({"llamacpp", "ollama"})

EMAIL_REDACTED = "[email redacted]"
PHONE_REDACTED = "[phone redacted]"
IBAN_REDACTED = "[iban redacted]"

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

# Belgian/EU shapes present in the demo data: "+32 470 12 34 56",
# "0470/12.34.56", "02 555 12 12". Matched loosely and then validated by digit
# count so that datetimes, ticket ids and prices survive.
_PHONE = re.compile(
    r"(?<![\w+])"
    r"(?:"
    r"\+\d{1,3}(?:[ .-]?\d{1,4}){2,5}"  # international: +32 470 12 34 56
    r"|"
    r"0\d{1,3}(?:[ ./-]?\d{2,3}){1,4}"  # national: 0470/12.34.56
    r")"
    r"(?!\w)"
)

_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}[ ]?[A-Z0-9]{1,4}\b")

_MIN_PHONE_DIGITS = 7


def _provider(config: Any) -> str:
    return str(getattr(config, "llm_provider", "") or "").strip().lower()


def is_third_party(config: Any) -> bool:
    """True when the configured provider runs outside our infrastructure."""
    return _provider(config) in THIRD_PARTY_PROVIDERS


def assert_egress_allowed(config: Any) -> None:
    """Refuse a third-party provider that nobody has acknowledged.

    Raises:
        ValueError: when the provider is third-party and
            ``ALLOW_THIRD_PARTY_LLM`` is not set to true.
    """
    if not is_third_party(config):
        return
    if getattr(config, "allow_third_party_llm", False):
        return
    raise ValueError(
        f"LLM_PROVIDER={_provider(config)} sends ticket and customer data to a "
        "third party. Set ALLOW_THIRD_PARTY_LLM=1 only once a data processing "
        "agreement covers it, or run the local provider (llamacpp/ollama)."
    )


def _redact_phone(match: re.Match[str]) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    return PHONE_REDACTED if len(digits) >= _MIN_PHONE_DIGITS else match.group(0)


def redact_text(text: str) -> str:
    """Redact direct identifiers from a string destined for a third party."""
    if not text:
        return text
    text = _EMAIL.sub(EMAIL_REDACTED, text)
    text = _IBAN.sub(IBAN_REDACTED, text)
    return _PHONE.sub(_redact_phone, text)


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {key: _redact_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_redact_value(item) for item in value)
    return value


def redact_content(content: Any) -> Any:
    """Redact a message body, which may be a string or a list of content blocks."""
    return _redact_value(content)


def redact_message(message: Any) -> Any:
    """Return a redacted copy of a chat message, leaving the original intact.

    The stored conversation keeps the real values so the platform's own record
    stays accurate; only the copy handed to a third-party model is minimised.
    """
    updates: dict[str, Any] = {}

    content = getattr(message, "content", None)
    if content:
        redacted = redact_content(content)
        if redacted != content:
            updates["content"] = redacted

    # A customer email used as a tool argument leaves in exactly the same way a
    # ticket body does, so arguments are minimised too. The checkpoint keeps the
    # original call, so replay against our own services is unaffected.
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        redacted_calls = [
            {**call, "args": _redact_value(call.get("args", {}))} for call in tool_calls
        ]
        if redacted_calls != list(tool_calls):
            updates["tool_calls"] = redacted_calls

    if not updates:
        return message

    try:
        return message.model_copy(update=updates)
    except AttributeError:  # pragma: no cover - defensive for non-pydantic messages
        return message


def redact_messages(messages: Any) -> list[Any]:
    """Redacted copies of every message in a model request."""
    return [redact_message(message) for message in messages]
