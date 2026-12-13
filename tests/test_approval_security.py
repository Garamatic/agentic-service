"""Security regression tests for AI-02 approval enforcement.

Verifies:
1. ``approve_request`` is not exposed on the tool registry or LangGraph surface.
2. Approval grants are bound to both action and amount, and are single-use.
3. ``create_invoice``, ``post_invoice``, ``register_payment``, and ``send_email``
   enforce human approval at both the tool interceptor and service layers.
4. ``ApprovalStore.approve`` records ``approver_id``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from agentic_service.agent import AgentToolkit
from agentic_service.approval import ApprovalRequiredError, ApprovalStore
from agentic_service.config import get_settings
from agentic_service.service import GaramaticService
from agentic_service.tools import (  # noqa: F401
    customer_tools,
    email_tools,
    invoice_tools,
    system_tools,
    ticket_tools,
)
from agentic_service.tools.adapters import LangGraphAdapter
from agentic_service.tools.registry import get_registry


@pytest.fixture
async def wired_env():
    """Real GaramaticService + ApprovalStore(":memory:") with mocked downstream ports."""
    store = ApprovalStore(":memory:")
    await store.initialize()

    ticket_port = AsyncMock()
    ticket_port.resolve_ticket.return_value = {
        "id": "T-123",
        "title": "Server repair",
        "customer_id": "cust@example.com",
        "customer_name": "Jane Doe",
    }
    ticket_port.get_ticket.return_value = {
        "id": "T-123",
        "title": "Server repair",
        "customer_id": "cust@example.com",
        "customer_name": "Jane Doe",
    }

    odoo_port = AsyncMock()
    odoo_port.post_invoice.return_value = {"status": "posted"}
    odoo_port.register_payment.return_value = {"status": "paid"}

    mq_port = AsyncMock()
    mq_port.publish = AsyncMock()

    service = GaramaticService(ticket_port, odoo_port, mq_port, approval_store=store)
    tools = {t.name: t for t in LangGraphAdapter(get_registry()).tools(service)}
    yield service, store, tools, ticket_port, odoo_port, mq_port
    await store.close()


class TestApproveRequestRemoved:
    def test_approve_request_absent_from_registry_and_toolkit(self, wired_env) -> None:
        service, _, tools, *_ = wired_env
        assert "approve_request" not in get_registry().names()
        assert "approve_request" not in tools
        toolkit_names = {t.name for t in AgentToolkit(service).get_tools()}
        assert "approve_request" not in toolkit_names

    @pytest.mark.asyncio
    async def test_request_human_approval_points_out_of_band(self, wired_env) -> None:
        _, _, tools, *_ = wired_env
        threshold = get_settings().approval_threshold
        res = await tools["request_human_approval"].ainvoke(
            {
                "action": "resolve_ticket:T-123",
                "details": "Large work order",
                "estimated_amount": threshold + 100,
            }
        )
        assert res["status"] == "approval_required"
        assert "approve_request(" not in res["message"]
        assert "/approvals/" in res["message"]


class TestBoundSingleUseGrants:
    @pytest.mark.asyncio
    async def test_grant_bound_to_action_and_amount_and_single_use(self, wired_env) -> None:
        _, store, tools, ticket_port, *_ = wired_env
        threshold = get_settings().approval_threshold
        approved_amount = threshold + 100
        larger_amount = approved_amount + 1000

        # Request approval for resolve_ticket:T-123 at approved_amount
        proposal = await tools["resolve_ticket"].ainvoke(
            {
                "ticket_id": "T-123",
                "resolution_notes": "Done",
                "billable_amount": approved_amount,
            }
        )
        assert proposal["status"] == "approval_required"
        approval_id = proposal["approval_id"]

        # Human approves out-of-band with approver identity
        assert await store.approve(approval_id, approver_id="alice@garamatic.example") is True

        # Wrong target ticket must be rejected
        wrong_ticket = await tools["resolve_ticket"].ainvoke(
            {
                "ticket_id": "T-999",
                "resolution_notes": "Done",
                "billable_amount": approved_amount,
                "approval_id": approval_id,
            }
        )
        assert wrong_ticket["status"] == "approval_required"
        ticket_port.resolve_ticket.assert_not_awaited()

        # Larger amount must be rejected
        too_large = await tools["resolve_ticket"].ainvoke(
            {
                "ticket_id": "T-123",
                "resolution_notes": "Done",
                "billable_amount": larger_amount,
                "approval_id": approval_id,
            }
        )
        assert too_large["status"] == "approval_required"
        ticket_port.resolve_ticket.assert_not_awaited()

        # Exact matching action and amount succeeds once
        ok = await tools["resolve_ticket"].ainvoke(
            {
                "ticket_id": "T-123",
                "resolution_notes": "Done",
                "billable_amount": approved_amount,
                "approval_id": approval_id,
            }
        )
        assert ok["status"] == "success"
        ticket_port.resolve_ticket.assert_awaited_once()

        # Replay of the consumed grant must fail
        replay = await tools["resolve_ticket"].ainvoke(
            {
                "ticket_id": "T-123",
                "resolution_notes": "Done again",
                "billable_amount": approved_amount,
                "approval_id": approval_id,
            }
        )
        assert replay["status"] == "approval_required"
        assert ticket_port.resolve_ticket.await_count == 1

        # Approver ID is recorded in the store
        cursor = await store._conn.execute(
            "SELECT status, approver_id, consumed_at FROM approvals WHERE id = ?",
            (approval_id,),
        )
        row = await cursor.fetchone()
        assert row is not None
        assert row[0] == "consumed"
        assert row[1] == "alice@garamatic.example"
        assert row[2] is not None


class TestFinancialAndEgressToolsGated:
    @pytest.mark.asyncio
    async def test_create_invoice_requires_and_consumes_approval(self, wired_env) -> None:
        _, store, tools, _, _, mq_port = wired_env
        amount = get_settings().approval_threshold + 250

        denied = await tools["create_invoice"].ainvoke(
            {"ticket_id": "T-123", "amount": amount, "description": "Hardware"}
        )
        assert denied["status"] == "approval_required"
        mq_port.publish.assert_not_awaited()

        approval_id = denied["approval_id"]
        assert await store.approve(approval_id, approver_id="bob") is True

        ok = await tools["create_invoice"].ainvoke(
            {
                "ticket_id": "T-123",
                "amount": amount,
                "description": "Hardware",
                "approval_id": approval_id,
            }
        )
        assert ok["status"] == "success"
        mq_port.publish.assert_awaited_once()

        replay = await tools["create_invoice"].ainvoke(
            {
                "ticket_id": "T-123",
                "amount": amount,
                "description": "Hardware",
                "approval_id": approval_id,
            }
        )
        assert replay["status"] == "approval_required"

    @pytest.mark.asyncio
    async def test_post_invoice_requires_mandatory_approval(self, wired_env) -> None:
        _, store, tools, _, odoo_port, _ = wired_env

        denied = await tools["post_invoice"].ainvoke({"invoice_id": "INV-42"})
        assert denied["status"] == "approval_required"
        odoo_port.post_invoice.assert_not_awaited()

        approval_id = denied["approval_id"]
        assert await store.approve(approval_id, approver_id="bob") is True

        # Wrong invoice_id rejected
        wrong = await tools["post_invoice"].ainvoke(
            {"invoice_id": "INV-99", "approval_id": approval_id}
        )
        assert wrong["status"] == "approval_required"
        odoo_port.post_invoice.assert_not_awaited()

        ok = await tools["post_invoice"].ainvoke(
            {"invoice_id": "INV-42", "approval_id": approval_id}
        )
        assert ok["status"] == "success"
        odoo_port.post_invoice.assert_awaited_once_with("INV-42")

        replay = await tools["post_invoice"].ainvoke(
            {"invoice_id": "INV-42", "approval_id": approval_id}
        )
        assert replay["status"] == "approval_required"

    @pytest.mark.asyncio
    async def test_register_payment_requires_approval_above_threshold(self, wired_env) -> None:
        _, store, tools, _, odoo_port, _ = wired_env
        amount = get_settings().approval_threshold + 50

        denied = await tools["register_payment"].ainvoke(
            {"invoice_id": "INV-42", "amount": amount}
        )
        assert denied["status"] == "approval_required"
        odoo_port.register_payment.assert_not_awaited()

        approval_id = denied["approval_id"]
        assert await store.approve(approval_id, approver_id="bob") is True

        ok = await tools["register_payment"].ainvoke(
            {"invoice_id": "INV-42", "amount": amount, "approval_id": approval_id}
        )
        assert ok["status"] == "success"
        odoo_port.register_payment.assert_awaited_once_with("INV-42", amount)

        replay = await tools["register_payment"].ainvoke(
            {"invoice_id": "INV-42", "amount": amount, "approval_id": approval_id}
        )
        assert replay["status"] == "approval_required"

    @pytest.mark.asyncio
    async def test_send_email_requires_mandatory_approval(self, wired_env) -> None:
        _, store, tools, _, _, mq_port = wired_env

        denied = await tools["send_email"].ainvoke(
            {
                "to_email": "customer@example.com",
                "subject": "Update",
                "body": "Hello",
            }
        )
        assert denied["status"] == "approval_required"
        mq_port.publish.assert_not_awaited()

        approval_id = denied["approval_id"]
        assert await store.approve(approval_id, approver_id="bob") is True

        # Wrong recipient rejected
        wrong = await tools["send_email"].ainvoke(
            {
                "to_email": "attacker@example.com",
                "subject": "Update",
                "body": "Hello",
                "approval_id": approval_id,
            }
        )
        assert wrong["status"] == "approval_required"
        mq_port.publish.assert_not_awaited()

        ok = await tools["send_email"].ainvoke(
            {
                "to_email": "customer@example.com",
                "subject": "Update",
                "body": "Hello",
                "approval_id": approval_id,
            }
        )
        assert ok["status"] == "success"
        mq_port.publish.assert_awaited_once()

        replay = await tools["send_email"].ainvoke(
            {
                "to_email": "customer@example.com",
                "subject": "Update",
                "body": "Hello",
                "approval_id": approval_id,
            }
        )
        assert replay["status"] == "approval_required"

    @pytest.mark.asyncio
    async def test_service_layer_enforces_approval_directly(self, wired_env) -> None:
        service, _, _, _, _, _ = wired_env
        amount = get_settings().approval_threshold + 100

        with pytest.raises(ApprovalRequiredError):
            await service.queue_invoice(ticket_id="T-123", amount=amount)

        with pytest.raises(ApprovalRequiredError):
            await service.register_payment("INV-42", amount)

        with pytest.raises(ApprovalRequiredError):
            await service.post_invoice("INV-42", require_approval=True)

        with pytest.raises(ApprovalRequiredError):
            await service.send_email(
                to_email="customer@example.com",
                subject="Update",
                body="Hello",
                require_approval=True,
            )
