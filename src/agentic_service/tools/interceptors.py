"""Interceptors for tool call pipelines.

Provides reusable wrappers that can be applied before the actual
handler is invoked. The primary interceptor is the approval gate.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

from ..approval import ApprovalRequiredError, generate_approval_id
from ..config import get_settings
from ..service import GaramaticService
from .types import ToolDefinition

# ------------------------------------------------------------------
# Approval interceptor
# ------------------------------------------------------------------


def _approval_action_key(tool_name: str, kwargs: dict[str, Any]) -> str:
    """Derive the canonical action key used to bind approval grants."""
    target = (
        kwargs.get("ticket_id")
        or kwargs.get("invoice_id")
        or kwargs.get("to_email")
        or "?"
    )
    return f"{tool_name}:{target}"


def with_approval(definition: ToolDefinition) -> Callable[..., Any]:
    """Wrap a tool handler with approval threshold checks.

    If ``definition.approval_threshold`` is None, the handler is
    returned unchanged.

    If ``definition.approval_threshold == 0`` (mandatory approval), an
    approved, action-bound ``approval_id`` is always required.

    Otherwise, the wrapper inspects the call arguments for a monetary
    amount (``billable_amount`` or ``amount``). If that amount exceeds
    the runtime approval threshold (from settings) and no valid,
    action- and amount-bound ``approval_id`` is provided, an
    :class:`ApprovalRequiredError` is raised.
    """
    if definition.approval_threshold is None:
        return definition.handler

    mandatory = definition.approval_threshold == 0

    async def wrapper(
        service: GaramaticService, **kwargs: Any
    ) -> dict[str, Any]:
        amount = kwargs.get("billable_amount", kwargs.get("amount", 0))
        threshold = get_settings().approval_threshold
        needs_approval = mandatory or bool(amount and amount > threshold)

        if needs_approval:
            action = _approval_action_key(definition.name, kwargs)
            check_amount = None if mandatory else float(amount)
            request_amount = 0.0 if mandatory else float(amount)
            approval_id = kwargs.get("approval_id")
            approval_store = service.approval_store
            if approval_id is None:
                if approval_store is not None:
                    new_id = await approval_store.create_request(action, request_amount)
                else:
                    new_id = generate_approval_id()
                if mandatory:
                    msg = (
                        f"Action '{action}' requires human approval. "
                        f"Approve out-of-band and retry with approval_id='{new_id}'."
                    )
                else:
                    msg = (
                        f"Amount €{amount:.2f} exceeds approval threshold "
                        f"of €{threshold:.2f}. "
                        f"Approve out-of-band and retry with approval_id='{new_id}'."
                    )
                raise ApprovalRequiredError(
                    msg,
                    approval_id=new_id,
                    amount=check_amount,
                )
            if approval_store is None or not await approval_store.is_approved(
                approval_id,
                action=action,
                amount=check_amount,
            ):
                raise ApprovalRequiredError(
                    f"Approval ID '{approval_id}' is not valid for '{action}', "
                    "does not cover the requested amount, or has expired. "
                    "Request a new approval and try again.",
                    amount=check_amount,
                )

        return cast(dict[str, Any], await definition.handler(service, **kwargs))

    return wrapper
