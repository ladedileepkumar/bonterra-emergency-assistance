"""Core domain service implementing auth, tenant isolation, and atomic funding operations."""

from __future__ import annotations

import logging
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from emergency_assistance.db import connect, get_db_path, immediate_transaction
from emergency_assistance.models import (
    ApproveAssistanceRequestInput,
    ApproveAssistanceRequestOutput,
    AssistanceRequest,
    BalanceSummary,
    CreateAssistanceRequestInput,
    CreateAssistanceRequestOutput,
    DomainValidationError,
    ForbiddenError,
    FundSummary,
    GetAssistanceRequestInput,
    GetAssistanceRequestOutput,
    GetFundingSummaryInput,
    GetFundingSummaryOutput,
    InsufficientFundsError,
    InvalidStateTransitionError,
    ListAssistanceRequestsInput,
    ListAssistanceRequestsOutput,
    ListFundsInput,
    ListFundsOutput,
    ListParticipantsInput,
    ListParticipantsOutput,
    NotFoundError,
    Participant,
    RecordPaymentInput,
    RecordPaymentOutput,
    RejectAssistanceRequestInput,
    RejectAssistanceRequestOutput,
    RequestStatus,
    StaffContext,
    StaffRole,
    UnauthenticatedError,
    format_cents_to_usd,
    parse_usd_to_cents,
)

logger = logging.getLogger(__name__)

STAFF_ID_ENV = "BONTERRA_STAFF_ID"
ALL_ROLES: frozenset[StaffRole] = frozenset({"case_worker", "program_manager", "finance_staff"})

TModel = TypeVar("TModel", bound=BaseModel)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _validate_input(model_cls: type[TModel], payload: dict[str, object]) -> TModel:
    try:
        return model_cls.model_validate(payload)
    except ValidationError as exc:
        field_errors = [
            {
                "field": ".".join(str(part) for part in err["loc"]),
                "message": err["msg"],
            }
            for err in exc.errors()
        ]
        summary = "; ".join(f"{e['field']}: {e['message']}" for e in field_errors)
        raise DomainValidationError(
            f"Invalid input: {summary}",
            details={"errors": field_errors},
        ) from exc


def _row_to_participant(row: sqlite3.Row) -> Participant:
    return Participant(
        id=str(row["id"]),
        nonprofit_id=str(row["nonprofit_id"]),
        name=str(row["name"]),
    )


def _row_to_fund(row: sqlite3.Row) -> FundSummary:
    return FundSummary.from_cents(
        id=str(row["id"]),
        nonprofit_id=str(row["nonprofit_id"]),
        name=str(row["name"]),
        allocated_cents=int(row["allocated_cents"]),
        committed_cents=int(row["committed_cents"]),
        paid_cents=int(row["paid_cents"]),
    )


def _row_to_request(row: sqlite3.Row) -> AssistanceRequest:
    amount_cents = int(row["amount_cents"])
    status_val: RequestStatus = row["status"]
    return AssistanceRequest(
        id=str(row["id"]),
        nonprofit_id=str(row["nonprofit_id"]),
        participant_id=str(row["participant_id"]),
        fund_id=str(row["fund_id"]),
        purpose=str(row["purpose"]),
        amount_cents=amount_cents,
        amount_usd=format_cents_to_usd(amount_cents),
        status=status_val,
        created_by=str(row["created_by"]),
        created_at=str(row["created_at"]),
        decided_by=None if row["decided_by"] is None else str(row["decided_by"]),
        decided_at=None if row["decided_at"] is None else str(row["decided_at"]),
        decision_note=None if row["decision_note"] is None else str(row["decision_note"]),
        paid_by=None if row["paid_by"] is None else str(row["paid_by"]),
        paid_at=None if row["paid_at"] is None else str(row["paid_at"]),
        payment_reference=(
            None if row["payment_reference"] is None else str(row["payment_reference"])
        ),
    )


class EmergencyAssistanceService:
    """Application service enforcing identity, roles, tenant boundaries, and exact cent math."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = get_db_path(db_path)

    def _resolve_caller(
        self,
        conn: sqlite3.Connection,
        staff_id: str | None = None,
    ) -> StaffContext:
        raw_id = staff_id if staff_id is not None else os.environ.get(STAFF_ID_ENV)
        cleaned_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not cleaned_id:
            raise UnauthenticatedError(
                f"Missing caller identity. Configure environment variable {STAFF_ID_ENV}."
            )

        row = conn.execute(
            "SELECT id, nonprofit_id, name, role FROM staff_users WHERE id = ?",
            (cleaned_id,),
        ).fetchone()
        if row is None:
            raise UnauthenticatedError(
                f"Unknown caller identity '{cleaned_id}'.",
                details={"staff_id": cleaned_id},
            )

        role_val: StaffRole = row["role"]
        return StaffContext(
            id=str(row["id"]),
            nonprofit_id=str(row["nonprofit_id"]),
            name=str(row["name"]),
            role=role_val,
        )

    @staticmethod
    def _require_roles(
        caller: StaffContext,
        allowed: frozenset[StaffRole],
        action: str,
    ) -> None:
        if caller.role not in allowed:
            raise ForbiddenError(
                f"Role '{caller.role}' is not permitted to perform '{action}'.",
                details={
                    "role": caller.role,
                    "allowed_roles": sorted(allowed),
                    "action": action,
                },
            )

    def list_participants(
        self,
        *,
        search: str | None = None,
        staff_id: str | None = None,
    ) -> ListParticipantsOutput:
        with closing(connect(self.db_path)) as conn:
            caller = self._resolve_caller(conn, staff_id)
            self._require_roles(caller, ALL_ROLES, "list_participants")
            params = _validate_input(ListParticipantsInput, {"search": search})

            if params.search is not None:
                pattern = f"%{_escape_like(params.search)}%"
                rows = conn.execute(
                    """
                    SELECT id, nonprofit_id, name
                    FROM participants
                    WHERE nonprofit_id = ?
                      AND LOWER(name) LIKE LOWER(?) ESCAPE '\\'
                    ORDER BY id ASC
                    """,
                    (caller.nonprofit_id, pattern),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, nonprofit_id, name
                    FROM participants
                    WHERE nonprofit_id = ?
                    ORDER BY id ASC
                    """,
                    (caller.nonprofit_id,),
                ).fetchall()

            return ListParticipantsOutput(participants=[_row_to_participant(row) for row in rows])

    def list_funds(self, *, staff_id: str | None = None) -> ListFundsOutput:
        with closing(connect(self.db_path)) as conn:
            caller = self._resolve_caller(conn, staff_id)
            self._require_roles(caller, ALL_ROLES, "list_funds")
            _validate_input(ListFundsInput, {})

            rows = conn.execute(
                """
                SELECT id, nonprofit_id, name, allocated_cents, committed_cents, paid_cents
                FROM funds
                WHERE nonprofit_id = ?
                ORDER BY id ASC
                """,
                (caller.nonprofit_id,),
            ).fetchall()

            return ListFundsOutput(funds=[_row_to_fund(row) for row in rows])

    def get_funding_summary(
        self,
        *,
        fund_id: str | None = None,
        staff_id: str | None = None,
    ) -> GetFundingSummaryOutput:
        with closing(connect(self.db_path)) as conn:
            caller = self._resolve_caller(conn, staff_id)
            self._require_roles(caller, ALL_ROLES, "get_funding_summary")
            params = _validate_input(GetFundingSummaryInput, {"fund_id": fund_id})

            rows = conn.execute(
                """
                SELECT id, nonprofit_id, name, allocated_cents, committed_cents, paid_cents
                FROM funds
                WHERE nonprofit_id = ?
                ORDER BY id ASC
                """,
                (caller.nonprofit_id,),
            ).fetchall()

            all_funds = [_row_to_fund(row) for row in rows]
            totals = BalanceSummary.from_cents(
                allocated_cents=sum(f.allocated_cents for f in all_funds),
                committed_cents=sum(f.committed_cents for f in all_funds),
                paid_cents=sum(f.paid_cents for f in all_funds),
            )

            if params.fund_id is not None:
                matched = [f for f in all_funds if f.id == params.fund_id]
                if not matched:
                    raise NotFoundError(
                        f"Fund '{params.fund_id}' was not found.",
                        details={"fund_id": params.fund_id},
                    )
                selected_funds = matched
            else:
                selected_funds = all_funds

            return GetFundingSummaryOutput(
                nonprofit_id=caller.nonprofit_id,
                funds=selected_funds,
                totals=totals,
            )

    def create_assistance_request(
        self,
        *,
        participant_id: str,
        fund_id: str,
        purpose: str,
        amount_usd: str,
        staff_id: str | None = None,
    ) -> CreateAssistanceRequestOutput:
        with closing(connect(self.db_path)) as conn:
            caller = self._resolve_caller(conn, staff_id)
            self._require_roles(caller, frozenset({"case_worker"}), "create_assistance_request")
            params = _validate_input(
                CreateAssistanceRequestInput,
                {
                    "participant_id": participant_id,
                    "fund_id": fund_id,
                    "purpose": purpose,
                    "amount_usd": amount_usd,
                },
            )
            amount_cents = parse_usd_to_cents(params.amount_usd)

            with immediate_transaction(conn):
                participant = conn.execute(
                    "SELECT id FROM participants WHERE id = ? AND nonprofit_id = ?",
                    (params.participant_id, caller.nonprofit_id),
                ).fetchone()
                if participant is None:
                    raise NotFoundError(
                        f"Participant '{params.participant_id}' was not found.",
                        details={"participant_id": params.participant_id},
                    )

                fund = conn.execute(
                    "SELECT id FROM funds WHERE id = ? AND nonprofit_id = ?",
                    (params.fund_id, caller.nonprofit_id),
                ).fetchone()
                if fund is None:
                    raise NotFoundError(
                        f"Fund '{params.fund_id}' was not found.",
                        details={"fund_id": params.fund_id},
                    )

                request_id = f"req-{uuid.uuid4().hex[:12]}"
                created_at = _utc_now_iso()
                conn.execute(
                    """
                    INSERT INTO assistance_requests (
                        id, nonprofit_id, participant_id, fund_id, purpose,
                        amount_cents, status, created_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'Pending', ?, ?)
                    """,
                    (
                        request_id,
                        caller.nonprofit_id,
                        params.participant_id,
                        params.fund_id,
                        params.purpose,
                        amount_cents,
                        caller.id,
                        created_at,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM assistance_requests WHERE id = ? AND nonprofit_id = ?",
                    (request_id, caller.nonprofit_id),
                ).fetchone()
                assert row is not None

            logger.info(
                "Created request %s (nonprofit=%s, fund=%s, amount_cents=%d, by=%s)",
                request_id,
                caller.nonprofit_id,
                params.fund_id,
                amount_cents,
                caller.id,
            )
            return CreateAssistanceRequestOutput(request=_row_to_request(row))

    def list_assistance_requests(
        self,
        *,
        status: str | None = None,
        fund_id: str | None = None,
        participant_id: str | None = None,
        staff_id: str | None = None,
    ) -> ListAssistanceRequestsOutput:
        with closing(connect(self.db_path)) as conn:
            caller = self._resolve_caller(conn, staff_id)
            self._require_roles(caller, ALL_ROLES, "list_assistance_requests")
            params = _validate_input(
                ListAssistanceRequestsInput,
                {
                    "status": status,
                    "fund_id": fund_id,
                    "participant_id": participant_id,
                },
            )

            clauses = ["nonprofit_id = ?"]
            sql_params: list[object] = [caller.nonprofit_id]
            if params.status is not None:
                clauses.append("status = ?")
                sql_params.append(params.status)
            if params.fund_id is not None:
                clauses.append("fund_id = ?")
                sql_params.append(params.fund_id)
            if params.participant_id is not None:
                clauses.append("participant_id = ?")
                sql_params.append(params.participant_id)

            query = (
                "SELECT * FROM assistance_requests "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at DESC, id ASC"
            )
            rows = conn.execute(query, sql_params).fetchall()
            return ListAssistanceRequestsOutput(requests=[_row_to_request(row) for row in rows])

    def get_assistance_request(
        self,
        *,
        request_id: str,
        staff_id: str | None = None,
    ) -> GetAssistanceRequestOutput:
        with closing(connect(self.db_path)) as conn:
            caller = self._resolve_caller(conn, staff_id)
            self._require_roles(caller, ALL_ROLES, "get_assistance_request")
            params = _validate_input(GetAssistanceRequestInput, {"request_id": request_id})

            row = conn.execute(
                "SELECT * FROM assistance_requests WHERE id = ? AND nonprofit_id = ?",
                (params.request_id, caller.nonprofit_id),
            ).fetchone()
            if row is None:
                raise NotFoundError(
                    f"Assistance request '{params.request_id}' was not found.",
                    details={"request_id": params.request_id},
                )

            return GetAssistanceRequestOutput(request=_row_to_request(row))

    def approve_assistance_request(
        self,
        *,
        request_id: str,
        decision_note: str | None = None,
        staff_id: str | None = None,
    ) -> ApproveAssistanceRequestOutput:
        with closing(connect(self.db_path)) as conn:
            caller = self._resolve_caller(conn, staff_id)
            self._require_roles(
                caller, frozenset({"program_manager"}), "approve_assistance_request"
            )
            params = _validate_input(
                ApproveAssistanceRequestInput,
                {"request_id": request_id, "decision_note": decision_note},
            )

            with immediate_transaction(conn):
                req_row = conn.execute(
                    "SELECT * FROM assistance_requests WHERE id = ? AND nonprofit_id = ?",
                    (params.request_id, caller.nonprofit_id),
                ).fetchone()
                if req_row is None:
                    raise NotFoundError(
                        f"Assistance request '{params.request_id}' was not found.",
                        details={"request_id": params.request_id},
                    )

                current_status = str(req_row["status"])
                if current_status != "Pending":
                    raise InvalidStateTransitionError(
                        f"Cannot approve request '{params.request_id}' in '{current_status}' "
                        "status; only 'Pending' requests can be approved.",
                        details={
                            "request_id": params.request_id,
                            "current_status": current_status,
                            "target_status": "Approved",
                        },
                    )

                amount_cents = int(req_row["amount_cents"])
                fund_id = str(req_row["fund_id"])

                fund_cursor = conn.execute(
                    """
                    UPDATE funds
                    SET committed_cents = committed_cents + ?
                    WHERE id = ?
                      AND nonprofit_id = ?
                      AND (allocated_cents - committed_cents - paid_cents) >= ?
                    """,
                    (amount_cents, fund_id, caller.nonprofit_id, amount_cents),
                )
                if fund_cursor.rowcount == 0:
                    fund_row = conn.execute(
                        """
                        SELECT allocated_cents, committed_cents, paid_cents
                        FROM funds
                        WHERE id = ? AND nonprofit_id = ?
                        """,
                        (fund_id, caller.nonprofit_id),
                    ).fetchone()
                    available_cents = (
                        int(fund_row["allocated_cents"])
                        - int(fund_row["committed_cents"])
                        - int(fund_row["paid_cents"])
                        if fund_row is not None
                        else 0
                    )
                    raise InsufficientFundsError(
                        f"Insufficient available funds in '{fund_id}': requested "
                        f"${format_cents_to_usd(amount_cents)}, available "
                        f"${format_cents_to_usd(available_cents)}.",
                        details={
                            "fund_id": fund_id,
                            "requested_cents": amount_cents,
                            "requested_usd": format_cents_to_usd(amount_cents),
                            "available_cents": available_cents,
                            "available_usd": format_cents_to_usd(available_cents),
                        },
                    )

                decided_at = _utc_now_iso()
                req_cursor = conn.execute(
                    """
                    UPDATE assistance_requests
                    SET status = 'Approved',
                        decided_by = ?,
                        decided_at = ?,
                        decision_note = ?
                    WHERE id = ?
                      AND nonprofit_id = ?
                      AND status = 'Pending'
                    """,
                    (
                        caller.id,
                        decided_at,
                        params.decision_note,
                        params.request_id,
                        caller.nonprofit_id,
                    ),
                )
                if req_cursor.rowcount != 1:
                    raise InvalidStateTransitionError(
                        f"Request '{params.request_id}' could not transition to 'Approved'.",
                        details={"request_id": params.request_id},
                    )

                updated_req = conn.execute(
                    "SELECT * FROM assistance_requests WHERE id = ? AND nonprofit_id = ?",
                    (params.request_id, caller.nonprofit_id),
                ).fetchone()
                updated_fund = conn.execute(
                    """
                    SELECT id, nonprofit_id, name, allocated_cents, committed_cents, paid_cents
                    FROM funds
                    WHERE id = ? AND nonprofit_id = ?
                    """,
                    (fund_id, caller.nonprofit_id),
                ).fetchone()
                assert updated_req is not None
                assert updated_fund is not None

            logger.info(
                "Approved request %s (nonprofit=%s, fund=%s, amount_cents=%d, by=%s)",
                params.request_id,
                caller.nonprofit_id,
                fund_id,
                amount_cents,
                caller.id,
            )
            return ApproveAssistanceRequestOutput(
                request=_row_to_request(updated_req),
                fund=_row_to_fund(updated_fund),
            )

    def reject_assistance_request(
        self,
        *,
        request_id: str,
        decision_note: str | None = None,
        staff_id: str | None = None,
    ) -> RejectAssistanceRequestOutput:
        with closing(connect(self.db_path)) as conn:
            caller = self._resolve_caller(conn, staff_id)
            self._require_roles(caller, frozenset({"program_manager"}), "reject_assistance_request")
            params = _validate_input(
                RejectAssistanceRequestInput,
                {"request_id": request_id, "decision_note": decision_note},
            )

            with immediate_transaction(conn):
                req_row = conn.execute(
                    "SELECT * FROM assistance_requests WHERE id = ? AND nonprofit_id = ?",
                    (params.request_id, caller.nonprofit_id),
                ).fetchone()
                if req_row is None:
                    raise NotFoundError(
                        f"Assistance request '{params.request_id}' was not found.",
                        details={"request_id": params.request_id},
                    )

                current_status = str(req_row["status"])
                if current_status != "Pending":
                    raise InvalidStateTransitionError(
                        f"Cannot reject request '{params.request_id}' in '{current_status}' "
                        "status; only 'Pending' requests can be rejected.",
                        details={
                            "request_id": params.request_id,
                            "current_status": current_status,
                            "target_status": "Rejected",
                        },
                    )

                decided_at = _utc_now_iso()
                req_cursor = conn.execute(
                    """
                    UPDATE assistance_requests
                    SET status = 'Rejected',
                        decided_by = ?,
                        decided_at = ?,
                        decision_note = ?
                    WHERE id = ?
                      AND nonprofit_id = ?
                      AND status = 'Pending'
                    """,
                    (
                        caller.id,
                        decided_at,
                        params.decision_note,
                        params.request_id,
                        caller.nonprofit_id,
                    ),
                )
                if req_cursor.rowcount != 1:
                    raise InvalidStateTransitionError(
                        f"Request '{params.request_id}' could not transition to 'Rejected'.",
                        details={"request_id": params.request_id},
                    )

                updated_req = conn.execute(
                    "SELECT * FROM assistance_requests WHERE id = ? AND nonprofit_id = ?",
                    (params.request_id, caller.nonprofit_id),
                ).fetchone()
                assert updated_req is not None

            logger.info(
                "Rejected request %s (nonprofit=%s, by=%s)",
                params.request_id,
                caller.nonprofit_id,
                caller.id,
            )
            return RejectAssistanceRequestOutput(request=_row_to_request(updated_req))

    def record_payment(
        self,
        *,
        request_id: str,
        payment_reference: str | None = None,
        staff_id: str | None = None,
    ) -> RecordPaymentOutput:
        with closing(connect(self.db_path)) as conn:
            caller = self._resolve_caller(conn, staff_id)
            self._require_roles(caller, frozenset({"finance_staff"}), "record_payment")
            params = _validate_input(
                RecordPaymentInput,
                {"request_id": request_id, "payment_reference": payment_reference},
            )

            with immediate_transaction(conn):
                req_row = conn.execute(
                    "SELECT * FROM assistance_requests WHERE id = ? AND nonprofit_id = ?",
                    (params.request_id, caller.nonprofit_id),
                ).fetchone()
                if req_row is None:
                    raise NotFoundError(
                        f"Assistance request '{params.request_id}' was not found.",
                        details={"request_id": params.request_id},
                    )

                current_status = str(req_row["status"])
                if current_status != "Approved":
                    raise InvalidStateTransitionError(
                        f"Cannot record payment for request '{params.request_id}' in "
                        f"'{current_status}' status; only 'Approved' requests can be paid.",
                        details={
                            "request_id": params.request_id,
                            "current_status": current_status,
                            "target_status": "Paid",
                        },
                    )

                amount_cents = int(req_row["amount_cents"])
                fund_id = str(req_row["fund_id"])

                fund_cursor = conn.execute(
                    """
                    UPDATE funds
                    SET committed_cents = committed_cents - ?,
                        paid_cents = paid_cents + ?
                    WHERE id = ?
                      AND nonprofit_id = ?
                      AND committed_cents >= ?
                    """,
                    (amount_cents, amount_cents, fund_id, caller.nonprofit_id, amount_cents),
                )
                if fund_cursor.rowcount != 1:
                    raise InvalidStateTransitionError(
                        f"Committed balance for fund '{fund_id}' could not cover payment.",
                        details={"request_id": params.request_id, "fund_id": fund_id},
                    )

                paid_at = _utc_now_iso()
                reference = (
                    params.payment_reference
                    if params.payment_reference is not None
                    else f"SIM-PAY-{uuid.uuid4().hex[:12].upper()}"
                )
                req_cursor = conn.execute(
                    """
                    UPDATE assistance_requests
                    SET status = 'Paid',
                        paid_by = ?,
                        paid_at = ?,
                        payment_reference = ?
                    WHERE id = ?
                      AND nonprofit_id = ?
                      AND status = 'Approved'
                    """,
                    (
                        caller.id,
                        paid_at,
                        reference,
                        params.request_id,
                        caller.nonprofit_id,
                    ),
                )
                if req_cursor.rowcount != 1:
                    raise InvalidStateTransitionError(
                        f"Request '{params.request_id}' could not transition to 'Paid'.",
                        details={"request_id": params.request_id},
                    )

                updated_req = conn.execute(
                    "SELECT * FROM assistance_requests WHERE id = ? AND nonprofit_id = ?",
                    (params.request_id, caller.nonprofit_id),
                ).fetchone()
                updated_fund = conn.execute(
                    """
                    SELECT id, nonprofit_id, name, allocated_cents, committed_cents, paid_cents
                    FROM funds
                    WHERE id = ? AND nonprofit_id = ?
                    """,
                    (fund_id, caller.nonprofit_id),
                ).fetchone()
                assert updated_req is not None
                assert updated_fund is not None

            logger.info(
                "Recorded payment for request %s (nonprofit=%s, fund=%s, ref=%s, by=%s)",
                params.request_id,
                caller.nonprofit_id,
                fund_id,
                reference,
                caller.id,
            )
            return RecordPaymentOutput(
                request=_row_to_request(updated_req),
                fund=_row_to_fund(updated_fund),
            )
