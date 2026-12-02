"""MCP stdio server wiring all 9 Emergency Assistance Funding tools via mcp==2.3.0."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Annotated, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from emergency_assistance.models import (
    ApproveAssistanceRequestOutput,
    CreateAssistanceRequestOutput,
    DomainError,
    GetAssistanceRequestOutput,
    GetFundingSummaryOutput,
    ListAssistanceRequestsOutput,
    ListFundsOutput,
    ListParticipantsOutput,
    RecordPaymentOutput,
    RejectAssistanceRequestOutput,
    RequestStatus,
)
from emergency_assistance.service import EmergencyAssistanceService

TResult = TypeVar("TResult")

SERVER_NAME = "emergency-assistance-funding"
SERVER_INSTRUCTIONS = (
    "Headless Emergency Assistance Funding server. Caller identity, role, and nonprofit "
    "tenant are resolved strictly from server environment configuration (BONTERRA_STAFF_ID). "
    "Monetary inputs use exact USD decimal strings (e.g. '300' or '300.00')."
)

READ_ONLY_ANNOTATIONS = ToolAnnotations(
    read_only_hint=True,
    open_world_hint=False,
)

MUTATING_ANNOTATIONS = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)


def _execute(operation: Callable[[], TResult]) -> TResult:
    """Run a service operation and map domain/auth errors to structured JSON ToolError."""
    try:
        return operation()
    except DomainError as exc:
        raise ToolError(exc.to_json()) from exc


def create_mcp_server(db_path: Path | str | None = None) -> MCPServer:
    """Create and configure an MCPServer instance with all 9 domain tools."""
    service = EmergencyAssistanceService(db_path)
    mcp = MCPServer(name=SERVER_NAME, instructions=SERVER_INSTRUCTIONS)

    @mcp.tool(
        name="list_participants",
        annotations=READ_ONLY_ANNOTATIONS,
        structured_output=True,
    )
    def list_participants(
        search: Annotated[
            str | None,
            Field(description="Optional case-insensitive substring filter on participant name."),
        ] = None,
    ) -> ListParticipantsOutput:
        """List participants belonging to the caller's nonprofit."""
        return _execute(lambda: service.list_participants(search=search))

    @mcp.tool(
        name="list_funds",
        annotations=READ_ONLY_ANNOTATIONS,
        structured_output=True,
    )
    def list_funds() -> ListFundsOutput:
        """List grant funds and current balances for the caller's nonprofit."""
        return _execute(lambda: service.list_funds())

    @mcp.tool(
        name="get_funding_summary",
        annotations=READ_ONLY_ANNOTATIONS,
        structured_output=True,
    )
    def get_funding_summary(
        fund_id: Annotated[
            str | None,
            Field(description="Optional fund ID within the caller's nonprofit."),
        ] = None,
    ) -> GetFundingSummaryOutput:
        """Retrieve per-fund and organization-wide allocated, committed, paid, and available USD."""
        return _execute(lambda: service.get_funding_summary(fund_id=fund_id))

    @mcp.tool(
        name="create_assistance_request",
        annotations=MUTATING_ANNOTATIONS,
        structured_output=True,
    )
    def create_assistance_request(
        participant_id: Annotated[
            str,
            Field(description="Existing participant ID in the caller's nonprofit."),
        ],
        fund_id: Annotated[
            str,
            Field(description="Existing fund ID in the caller's nonprofit."),
        ],
        purpose: Annotated[
            str,
            Field(description="Reason for emergency assistance (1-500 characters)."),
        ],
        amount_usd: Annotated[
            str,
            Field(
                description=(
                    "Positive USD decimal string with up to 2 decimal places "
                    "(e.g. '300' or '300.00')."
                )
            ),
        ],
    ) -> CreateAssistanceRequestOutput:
        """Submit a new Pending assistance request (case_worker only). Does not reserve funds."""
        return _execute(
            lambda: service.create_assistance_request(
                participant_id=participant_id,
                fund_id=fund_id,
                purpose=purpose,
                amount_usd=amount_usd,
            )
        )

    @mcp.tool(
        name="list_assistance_requests",
        annotations=READ_ONLY_ANNOTATIONS,
        structured_output=True,
    )
    def list_assistance_requests(
        status: Annotated[
            RequestStatus | None,
            Field(description="Optional status filter: Pending, Approved, Rejected, or Paid."),
        ] = None,
        fund_id: Annotated[
            str | None,
            Field(description="Optional fund ID filter."),
        ] = None,
        participant_id: Annotated[
            str | None,
            Field(description="Optional participant ID filter."),
        ] = None,
    ) -> ListAssistanceRequestsOutput:
        """List assistance requests for the caller's nonprofit with optional filters."""
        return _execute(
            lambda: service.list_assistance_requests(
                status=status,
                fund_id=fund_id,
                participant_id=participant_id,
            )
        )

    @mcp.tool(
        name="get_assistance_request",
        annotations=READ_ONLY_ANNOTATIONS,
        structured_output=True,
    )
    def get_assistance_request(
        request_id: Annotated[
            str,
            Field(description="Assistance request ID within the caller's nonprofit."),
        ],
    ) -> GetAssistanceRequestOutput:
        """Retrieve a single assistance request by ID for the caller's nonprofit."""
        return _execute(lambda: service.get_assistance_request(request_id=request_id))

    @mcp.tool(
        name="approve_assistance_request",
        annotations=MUTATING_ANNOTATIONS,
        structured_output=True,
    )
    def approve_assistance_request(
        request_id: Annotated[
            str,
            Field(description="Pending assistance request ID to approve."),
        ],
        decision_note: Annotated[
            str | None,
            Field(description="Optional approval note (1-500 characters)."),
        ] = None,
    ) -> ApproveAssistanceRequestOutput:
        """Atomically approve a Pending request and reserve its full amount (program_manager)."""
        return _execute(
            lambda: service.approve_assistance_request(
                request_id=request_id,
                decision_note=decision_note,
            )
        )

    @mcp.tool(
        name="reject_assistance_request",
        annotations=MUTATING_ANNOTATIONS,
        structured_output=True,
    )
    def reject_assistance_request(
        request_id: Annotated[
            str,
            Field(description="Pending assistance request ID to reject."),
        ],
        decision_note: Annotated[
            str | None,
            Field(description="Optional rejection reason (1-500 characters)."),
        ] = None,
    ) -> RejectAssistanceRequestOutput:
        """Reject a Pending assistance request without modifying fund balances (program_manager)."""
        return _execute(
            lambda: service.reject_assistance_request(
                request_id=request_id,
                decision_note=decision_note,
            )
        )

    @mcp.tool(
        name="record_payment",
        annotations=MUTATING_ANNOTATIONS,
        structured_output=True,
    )
    def record_payment(
        request_id: Annotated[
            str,
            Field(description="Approved assistance request ID to mark as Paid."),
        ],
        payment_reference: Annotated[
            str | None,
            Field(description="Optional payment reference; auto-generated if omitted."),
        ] = None,
    ) -> RecordPaymentOutput:
        """Record a simulated full payment for an Approved request (finance_staff only)."""
        return _execute(
            lambda: service.record_payment(
                request_id=request_id,
                payment_reference=payment_reference,
            )
        )

    return mcp