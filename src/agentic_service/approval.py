"""Approval store for human-in-the-loop invoice approval.

Tracks approval requests and grants for high-value operations
that exceed the configurable threshold.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

logger = structlog.get_logger()

APPROVAL_TTL_MINUTES = 30


def generate_approval_id() -> str:
    """Generate a unique, human-readable approval ID."""
    short = uuid.uuid4().hex[:12]
    return f"ap-{short}"


class ApprovalRequiredError(Exception):
    """Raised when an operation exceeds the approval threshold.

    The caller must obtain an approval ID via `request_human_approval`
    and retry the operation with that ID.
    """

    def __init__(self, message: str, approval_id: str | None = None, amount: float | None = None):
        self.approval_id = approval_id
        self.amount = amount
        super().__init__(message)


class ApprovalStore:
    """Persistent store for approval requests and grants.

    Tracks pending/approved/rejected status with TTL expiry.
    """

    def __init__(self, db_path: str | None = None) -> None:
        self._db_path = db_path or ":memory:"
        self._conn: Any = None

    async def initialize(self) -> None:
        """Open database connection and create table."""
        import aiosqlite

        if self._conn is not None:
            return
        self._conn = await aiosqlite.connect(self._db_path)
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS approvals (
                id TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                estimated_amount REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                approved_at TEXT,
                approver_id TEXT,
                consumed_at TEXT,
                rejected_at TEXT,
                rejected_by TEXT
            )
            """
        )
        # Ensure columns exist for databases created before action/approver binding
        cursor = await self._conn.execute("PRAGMA table_info(approvals)")
        columns = {row[1] for row in await cursor.fetchall()}
        if "approver_id" not in columns:
            await self._conn.execute("ALTER TABLE approvals ADD COLUMN approver_id TEXT")
        if "consumed_at" not in columns:
            await self._conn.execute("ALTER TABLE approvals ADD COLUMN consumed_at TEXT")
        if "rejected_at" not in columns:
            await self._conn.execute("ALTER TABLE approvals ADD COLUMN rejected_at TEXT")
        if "rejected_by" not in columns:
            await self._conn.execute("ALTER TABLE approvals ADD COLUMN rejected_by TEXT")
        await self._conn.commit()
        logger.info("approval_store.initialized", db=self._db_path)

    async def create_request(
        self,
        action: str,
        estimated_amount: float,
    ) -> str:
        """Create a new approval request and return its ID."""
        approval_id = generate_approval_id()
        now = datetime.now(UTC)
        expires_at = now + timedelta(minutes=APPROVAL_TTL_MINUTES)

        await self._conn.execute(
            """
            INSERT INTO approvals (id, action, estimated_amount, status, created_at, expires_at)
            VALUES (?, ?, ?, 'pending', ?, ?)
            """,
            (approval_id, action, estimated_amount, now.isoformat(), expires_at.isoformat()),
        )
        await self._conn.commit()
        logger.info(
            "approval.request_created",
            approval_id=approval_id,
            action=action,
            amount=estimated_amount,
        )
        return approval_id

    async def is_approved(
        self,
        approval_id: str,
        *,
        action: str | None = None,
        amount: float | None = None,
    ) -> bool:
        """Check if an approval ID is approved, unexpired, and matches action/amount."""
        if self._conn is None:
            return False
        cursor = await self._conn.execute(
            """
            SELECT action, estimated_amount, status, expires_at FROM approvals WHERE id = ?
            """,
            (approval_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return False
        row_action, row_amount, status, expires_at_str = row
        if status != "approved":
            return False
        expires_at = datetime.fromisoformat(expires_at_str)
        if datetime.now(UTC) > expires_at:
            return False
        if action is not None and row_action != action:
            return False
        return not (amount is not None and amount > row_amount)

    async def consume(
        self,
        approval_id: str,
        *,
        action: str,
        amount: float | None = None,
    ) -> bool:
        """Atomically verify and consume a single-use approval grant."""
        if self._conn is None:
            return False
        cursor = await self._conn.execute(
            """
            SELECT expires_at FROM approvals WHERE id = ? AND status = 'approved'
            """,
            (approval_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return False
        expires_at = datetime.fromisoformat(row[0])
        if datetime.now(UTC) > expires_at:
            return False

        now_iso = datetime.now(UTC).isoformat()
        update_cursor = await self._conn.execute(
            """
            UPDATE approvals
            SET status = 'consumed', consumed_at = ?
            WHERE id = ?
              AND status = 'approved'
              AND action = ?
              AND (? IS NULL OR estimated_amount >= ?)
            """,
            (now_iso, approval_id, action, amount, amount),
        )
        await self._conn.commit()
        consumed = bool(update_cursor.rowcount > 0)
        if consumed:
            logger.info(
                "approval.consumed",
                approval_id=approval_id,
                action=action,
                amount=amount,
            )
        return consumed

    async def get(self, approval_id: str) -> dict[str, Any] | None:
        """Read one approval row, with the columns as stored.

        The record is the evidence for the decision, so it is readable rather
        than only queryable through the private connection.
        """
        if self._conn is None:
            return None
        import aiosqlite

        self._conn.row_factory = aiosqlite.Row
        cursor = await self._conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def approve(self, approval_id: str, approver_id: str | None = None) -> bool:
        """Mark an approval request as approved and record approver identity."""
        if self._conn is None:
            return False
        cursor = await self._conn.execute(
            """
            UPDATE approvals SET status = 'approved', approved_at = ?, approver_id = ?
            WHERE id = ? AND status = 'pending'
            """,
            (datetime.now(UTC).isoformat(), approver_id, approval_id),
        )
        await self._conn.commit()
        approved = bool(cursor.rowcount > 0)
        if approved:
            logger.info(
                "approval.approved",
                approval_id=approval_id,
                approver_id=approver_id,
            )
        return approved

    async def reject(self, approval_id: str, rejected_by: str | None = None) -> bool:
        """Mark an approval request as rejected and record who decided."""
        if self._conn is None:
            return False
        cursor = await self._conn.execute(
            """
            UPDATE approvals
            SET status = 'rejected', rejected_at = ?, rejected_by = ?
            WHERE id = ? AND status = 'pending'
            """,
            (datetime.now(UTC).isoformat(), rejected_by, approval_id),
        )
        await self._conn.commit()
        rejected = bool(cursor.rowcount > 0)
        if rejected:
            logger.info("approval.rejected", approval_id=approval_id, rejected_by=rejected_by)
        return rejected

    async def close(self) -> None:
        """Close database connection."""
        if self._conn is not None:
            with contextlib.suppress(Exception):
                await self._conn.close()
            self._conn = None
