"""Tests for the third-party LLM egress controls (T-22).

The controls are fail-closed and apply to exactly one condition: the model runs
outside our infrastructure. These tests pin both halves — the refusal, and the
minimisation that happens once the refusal is acknowledged.
"""

from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver

from agentic_service.agent import create_agent
from agentic_service.config import Settings
from agentic_service.egress import (
    EMAIL_REDACTED,
    IBAN_REDACTED,
    PHONE_REDACTED,
    assert_egress_allowed,
    is_third_party,
    redact_messages,
    redact_text,
)
from agentic_service.llm_adapter import build_llm, validate_llm_config


def settings(**overrides) -> Settings:
    """Settings isolated from the developer's .env file."""
    return Settings(_env_file=None, **overrides)


# ------------------------------------------------------------------
# Provider classification and the refusal
# ------------------------------------------------------------------


class TestThirdPartyGate:
    def test_unset_provider_is_local(self):
        """An unset LLM_PROVIDER must not reach OpenAI."""
        assert settings().llm_provider == "llamacpp"
        assert is_third_party(settings()) is False

    @pytest.mark.parametrize("provider", ["openai", "openrouter", "OpenAI"])
    def test_third_party_is_refused_without_acknowledgement(self, provider):
        config = settings(llm_provider=provider)
        assert is_third_party(config) is True
        with pytest.raises(ValueError, match="third party"):
            assert_egress_allowed(config)

    @pytest.mark.parametrize("provider", ["llamacpp", "ollama"])
    def test_local_providers_always_allowed(self, provider):
        config = settings(llm_provider=provider)
        assert assert_egress_allowed(config) is None

    def test_acknowledgement_permits_a_third_party_provider(self):
        config = settings(llm_provider="openrouter", allow_third_party_llm=True)
        assert assert_egress_allowed(config) is None

    def test_validation_refuses_third_party_even_with_a_key(self):
        """A configured key is not an acknowledgement — the two are separate."""
        config = settings(
            llm_provider="openai",
            openai_api_key="sk-test-not-a-real-key",
            llm_model="gpt-4o-mini",
        )
        with pytest.raises(ValueError, match="ALLOW_THIRD_PARTY_LLM"):
            validate_llm_config(config)

    def test_build_llm_refuses_directly(self):
        """A caller that skips validate_llm_config must not bypass the decision."""
        with pytest.raises(ValueError, match="third party"):
            build_llm(settings(llm_provider="openai", openai_api_key="sk-x"))

    def test_local_provider_still_validates_its_own_requirements(self):
        with pytest.raises(ValueError, match="LLM_BASE_URL"):
            validate_llm_config(settings(llm_provider="llamacpp"))


# ------------------------------------------------------------------
# Minimisation
# ------------------------------------------------------------------


class TestRedaction:
    def test_email_is_redacted(self):
        assert redact_text("contact habitant@desgoffe.be") == f"contact {EMAIL_REDACTED}"

    @pytest.mark.parametrize(
        "phone",
        ["+32 470 12 34 56", "0470/12.34.56", "02 555 12 12"],
    )
    def test_phone_numbers_are_redacted(self, phone):
        assert redact_text(f"bellen naar {phone}") == f"bellen naar {PHONE_REDACTED}"

    def test_iban_is_redacted(self):
        assert redact_text("BE68 5390 0754 7034") == IBAN_REDACTED

    @pytest.mark.parametrize(
        "kept",
        [
            "Demande F6A944EA — Propreté",
            "created 2026-12-13T21:31:45Z",
            "priority 5, budget 500.00 EUR",
            "ticket 3C3A9917 filed",
            "status 200 in 12ms",
        ],
    )
    def test_operational_text_survives(self, kept):
        """Over-redaction destroys the answer, so non-identifiers must pass."""
        assert redact_text(kept) == kept

    def test_message_copy_leaves_the_original_intact(self):
        original = HumanMessage(content="mail habitant@desgoffe.be")
        redacted = redact_messages([original])[0]

        assert EMAIL_REDACTED in redacted.content
        assert "habitant@desgoffe.be" not in redacted.content
        assert original.content == "mail habitant@desgoffe.be"

    def test_tool_message_content_is_redacted(self):
        message = ToolMessage(
            content='{"customer": "habitant@desgoffe.be", "phone": "+32 470 12 34 56"}',
            tool_call_id="call_1",
        )
        redacted = redact_messages([message])[0]

        assert "habitant@desgoffe.be" not in redacted.content
        assert "+32 470 12 34 56" not in redacted.content

    def test_tool_call_arguments_are_redacted(self):
        """An email sent as a tool argument leaves exactly like a ticket body."""
        message = AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "call_1",
                    "name": "get_customer_context",
                    "args": {"customer_email": "habitant@desgoffe.be"},
                }
            ],
        )
        redacted = redact_messages([message])[0]

        assert redacted.tool_calls[0]["args"]["customer_email"] == EMAIL_REDACTED
        assert message.tool_calls[0]["args"]["customer_email"] == "habitant@desgoffe.be"


# ------------------------------------------------------------------
# The model call is the choke point
# ------------------------------------------------------------------


def _capturing_model(reply: str = "ok") -> MagicMock:
    model = MagicMock()
    model.bind_tools = MagicMock(return_value=model)
    model.invoke = MagicMock(return_value=AIMessage(content=reply))
    return model


def _run_once(config: Settings, model: MagicMock) -> list:
    with (
        patch("agentic_service.agent.get_settings", return_value=config),
        patch("agentic_service.agent.build_llm", return_value=model),
    ):
        graph = create_agent(service=MagicMock(), checkpointer=MemorySaver())
        graph.invoke(
            {"messages": [HumanMessage(content="Mail habitant@desgoffe.be")]},
            {"configurable": {"thread_id": "egress-thread"}},
        )

    assert model.invoke.called, "the model was never called"
    return model.invoke.call_args[0][0]


class TestModelCallEgress:
    def test_third_party_model_never_sees_the_email(self):
        model = _capturing_model()
        messages = _run_once(
            settings(llm_provider="openai", allow_third_party_llm=True), model
        )

        rendered = " ".join(str(getattr(m, "content", "")) for m in messages)
        assert "habitant@desgoffe.be" not in rendered
        assert EMAIL_REDACTED in rendered

    def test_local_model_sees_the_real_value(self):
        """Redacting a local model would only degrade answers."""
        model = _capturing_model()
        messages = _run_once(settings(llm_provider="llamacpp"), model)

        rendered = " ".join(str(getattr(m, "content", "")) for m in messages)
        assert "habitant@desgoffe.be" in rendered

    def test_redaction_can_be_disabled_deliberately(self):
        model = _capturing_model()
        messages = _run_once(
            settings(
                llm_provider="openai",
                allow_third_party_llm=True,
                redact_pii_for_third_party=False,
            ),
            model,
        )

        rendered = " ".join(str(getattr(m, "content", "")) for m in messages)
        assert "habitant@desgoffe.be" in rendered

    def test_agent_refuses_an_unacknowledged_provider(self):
        model = _capturing_model()
        with (
            patch(
                "agentic_service.agent.get_settings",
                return_value=settings(llm_provider="openrouter"),
            ),
            patch("agentic_service.agent.build_llm", return_value=model),
            pytest.raises(ValueError, match="third party"),
        ):
            create_agent(service=MagicMock(), checkpointer=MemorySaver())
