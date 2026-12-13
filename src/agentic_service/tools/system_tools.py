"""System tools — registered once, exposed via MCP and LangGraph adapters."""

from __future__ import annotations

from typing import Any

from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from ..config import get_settings
from ..service import GaramaticService
from .registry import get_registry
from .types import ToolDefinition

# ------------------------------------------------------------------
# Schemas
# ------------------------------------------------------------------


class RequestHumanApprovalSchema(BaseModel):
    """Schema for request_human_approval tool."""

    action: str = Field(..., description="Action description")
    details: str = Field(..., description="Details of the action")
    estimated_amount: float | None = Field(
        default=None, description="Estimated monetary amount"
    )


# ------------------------------------------------------------------
# Handlers
# ------------------------------------------------------------------


async def _request_human_approval(service: GaramaticService, **kwargs: Any) -> dict[str, Any]:
    action = kwargs["action"]
    _ = kwargs["details"]
    estimated_amount = kwargs.get("estimated_amount")
    approval_store = service.approval_store

    if estimated_amount is not None and estimated_amount > 0:
        threshold = get_settings().approval_threshold
        if estimated_amount > threshold:
            if approval_store is not None:
                approval_id = await approval_store.create_request(action, estimated_amount)
            else:
                from ..approval import generate_approval_id
                approval_id = generate_approval_id()

            return {
                "status": "approval_required",
                "approval_id": approval_id,
                "action": action,
                "estimated_amount": estimated_amount,
                "message": (
                    f"Approval required for '{action}' (€{estimated_amount:.2f}).\n"
                    f"Approval ID: {approval_id}\n"
                    f"A human operator must approve this out-of-band via "
                    f"POST /approvals/{approval_id}/approve.\n"
                    f"Once approved, retry the action with approval_id='{approval_id}'."
                ),
            }

    return {
        "status": "success",
        "action": action,
        "estimated_amount": estimated_amount,
        "message": f"Action '{action}' approved automatically (below threshold).",
    }


# ------------------------------------------------------------------
# Registration
# ------------------------------------------------------------------


def register_tools() -> None:
    registry = get_registry()
    registry.register(
        ToolDefinition(
            name="request_human_approval",
            schema=RequestHumanApprovalSchema,
            handler=_request_human_approval,
            description="Request human approval for sensitive actions like large invoices.",
            group="system",
            annotations=ToolAnnotations(
                title="Request human approval",
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=False,
            ),
        )
    )


# Auto-register on import
register_tools()
