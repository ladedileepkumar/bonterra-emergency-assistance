"""Exact USD money math, domain errors, and Pydantic MCP input/output models."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

StaffRole = Literal["case_worker", "program_manager", "finance_staff"]
RequestStatus = Literal["Pending", "Approved", "Rejected", "Paid"]
ErrorCode = Literal[
    "UNAUTHENTICATED",
    "FORBIDDEN",
    "NOT_FOUND",
    "VALIDATION_ERROR",
    "INSUFFICIENT_FUNDS",
    "INVALID_STATE_TRANSITION",
]

MAX_AMOUNT_CENTS = 1_000_000_000  # $10,000,000.00
USD_STRING_PATTERN = r"^\d+(\.\d{1,2})?$"
_USD_REGEX = re.compile(USD_STRING_PATTERN)


class StrictModel(BaseModel):
    """Base Pydantic model disallowing undeclared fields."""

    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------------------
# Structured error payloads & domain exceptions
# ---------------------------------------------------------------------------


class ErrorDetail(StrictModel):
    code: ErrorCode
    message: str
    details: dict[str, object] | None = None


class ErrorPayload(StrictModel):
    error: ErrorDetail


class DomainError(Exception):
    """Base domain exception mapped to structured MCP error responses."""

    code: ClassVar[ErrorCode]

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details = details

    def to_payload(self) -> ErrorPayload:
        return ErrorPayload(
            error=ErrorDetail(
                code=self.code,
                message=self.message,
                details=self.details,
            )
        )

    def to_json(self) -> str:
        return self.to_payload().model_dump_json()


class UnauthenticatedError(DomainError):
    code: ClassVar[ErrorCode] = "UNAUTHENTICATED"


class ForbiddenError(DomainError):
    code: ClassVar[ErrorCode] = "FORBIDDEN"


class NotFoundError(DomainError):
    code: ClassVar[ErrorCode] = "NOT_FOUND"


class DomainValidationError(DomainError):
    code: ClassVar[ErrorCode] = "VALIDATION_ERROR"


class InsufficientFundsError(DomainError):
    code: ClassVar[ErrorCode] = "INSUFFICIENT_FUNDS"


class InvalidStateTransitionError(DomainError):
    code: ClassVar[ErrorCode] = "INVALID_STATE_TRANSITION"


# ---------------------------------------------------------------------------
# Exact USD Decimal <-> integer cents helpers
# ---------------------------------------------------------------------------


def parse_usd_to_cents(raw: str) -> int:
    """Strictly parse a positive USD string (up to 2 decimals) into integer cents."""
    if not isinstance(raw, str):
        raise DomainValidationError(
            "amount_usd must be a string (e.g. '300' or '300.00').",
            details={"field": "amount_usd"},
        )

    cleaned = raw.strip()
    if not _USD_REGEX.fullmatch(cleaned):
        raise DomainValidationError(
            "amount_usd must be a positive USD decimal string with up to 2 decimal places "
            "(e.g. '300' or '300.00').",
            details={"field": "amount_usd", "received": raw},
        )

    try:
        value = Decimal(cleaned)
        cents = int((value * Decimal(100)).to_integral_exact())
    except (InvalidOperation, ValueError) as exc:
        raise DomainValidationError(
            "amount_usd could not be parsed as an exact USD amount.",
            details={"field": "amount_usd", "received": raw},
        ) from exc

    if cents <= 0:
        raise DomainValidationError(
            "amount_usd must be strictly greater than 0.00.",
            details={"field": "amount_usd", "received": raw},
        )

    if cents > MAX_AMOUNT_CENTS:
        raise DomainValidationError(
            f"amount_usd exceeds maximum allowed value ({format_cents_to_usd(MAX_AMOUNT_CENTS)}).",
            details={"field": "amount_usd", "received": raw},
        )

    return cents


def format_cents_to_usd(cents: int) -> str:
    """Format non-negative integer cents as an exact two-decimal USD string."""
    if isinstance(cents, bool) or not isinstance(cents, int) or cents < 0:
        raise ValueError(f"cents must be a non-negative integer, got {cents!r}")
    return f"{cents // 100}.{cents % 100:02d}"


def _strip_if_str(value: object) -> object:
    if isinstance(value, str):
        return value.strip()
    return value


# ---------------------------------------------------------------------------
# Shared domain entities & caller context
# ---------------------------------------------------------------------------


class StaffContext(StrictModel):
    """Server-resolved caller identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    nonprofit_id: str
    name: str
    role: StaffRole


class Participant(StrictModel):
    id: str
    nonprofit_id: str
    name: str


class BalanceSummary(StrictModel):
    allocated_cents: int = Field(ge=0)
    allocated_usd: str
    committed_cents: int = Field(ge=0)
    committed_usd: str
    paid_cents: int = Field(ge=0)
    paid_usd: str
    available_cents: int = Field(ge=0)
    available_usd: str

    @classmethod
    def from_cents(
        cls,
        *,
        allocated_cents: int,
        committed_cents: int,
        paid_cents: int,
    ) -> BalanceSummary:
        available_cents = allocated_cents - committed_cents - paid_cents
        return cls(
            allocated_cents=allocated_cents,
            allocated_usd=format_cents_to_usd(allocated_cents),
            committed_cents=committed_cents,
            committed_usd=format_cents_to_usd(committed_cents),
            paid_cents=paid_cents,
            paid_usd=format_cents_to_usd(paid_cents),
            available_cents=available_cents,
            available_usd=format_cents_to_usd(available_cents),
        )


class FundSummary(StrictModel):
    id: str
    nonprofit_id: str
    name: str
    allocated_cents: int = Field(ge=0)
    allocated_usd: str
    committed_cents: int = Field(ge=0)
    committed_usd: str
    paid_cents: int = Field(ge=0)
    paid_usd: str
    available_cents: int = Field(ge=0)
    available_usd: str

    @classmethod
    def from_cents(
        cls,
        *,
        id: str,
        nonprofit_id: str,
        name: str,
        allocated_cents: int,
        committed_cents: int,
        paid_cents: int,
    ) -> FundSummary:
        available_cents = allocated_cents - committed_cents - paid_cents
        return cls(
            id=id,
            nonprofit_id=nonprofit_id,
            name=name,
            allocated_cents=allocated_cents,
            allocated_usd=format_cents_to_usd(allocated_cents),
            committed_cents=committed_cents,
            committed_usd=format_cents_to_usd(committed_cents),
            paid_cents=paid_cents,
            paid_usd=format_cents_to_usd(paid_cents),
            available_cents=available_cents,
            available_usd=format_cents_to_usd(available_cents),
        )


class AssistanceRequest(StrictModel):
    id: str
    nonprofit_id: str
    participant_id: str
    fund_id: str
    purpose: str
    amount_cents: int = Field(ge=1)
    amount_usd: str
    status: RequestStatus
    created_by: str
    created_at: str
    decided_by: str | None
    decided_at: str | None
    decision_note: str | None
    paid_by: str | None
    paid_at: str | None
    payment_reference: str | None


# ---------------------------------------------------------------------------
# MCP Tool Input Models (matching docs/SPEC.md Appendix)
# ---------------------------------------------------------------------------


class ListParticipantsInput(StrictModel):
    search: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("search", mode="before")
    @classmethod
    def _trim_search(cls, value: object) -> object:
        return _strip_if_str(value)


class ListFundsInput(StrictModel):
    pass


class GetFundingSummaryInput(StrictModel):
    fund_id: str | None = Field(default=None, min_length=1)

    @field_validator("fund_id", mode="before")
    @classmethod
    def _trim_fund_id(cls, value: object) -> object:
        return _strip_if_str(value)


class CreateAssistanceRequestInput(StrictModel):
    participant_id: str = Field(min_length=1)
    fund_id: str = Field(min_length=1)
    purpose: str = Field(min_length=1, max_length=500)
    amount_usd: str = Field(
        pattern=USD_STRING_PATTERN,
        description="Positive USD amount with up to 2 decimal places (e.g. '300' or '300.00').",
    )

    @field_validator("participant_id", "fund_id", "purpose", "amount_usd", mode="before")
    @classmethod
    def _trim_fields(cls, value: object) -> object:
        return _strip_if_str(value)

    @field_validator("amount_usd")
    @classmethod
    def _validate_amount(cls, value: str) -> str:
        try:
            parse_usd_to_cents(value)
        except DomainValidationError as exc:
            raise ValueError(exc.message) from exc
        return value


class ListAssistanceRequestsInput(StrictModel):
    status: RequestStatus | None = None
    fund_id: str | None = Field(default=None, min_length=1)
    participant_id: str | None = Field(default=None, min_length=1)

    @field_validator("fund_id", "participant_id", mode="before")
    @classmethod
    def _trim_ids(cls, value: object) -> object:
        return _strip_if_str(value)


class GetAssistanceRequestInput(StrictModel):
    request_id: str = Field(min_length=1)

    @field_validator("request_id", mode="before")
    @classmethod
    def _trim_request_id(cls, value: object) -> object:
        return _strip_if_str(value)


class ApproveAssistanceRequestInput(StrictModel):
    request_id: str = Field(min_length=1)
    decision_note: str | None = Field(default=None, min_length=1, max_length=500)

    @field_validator("request_id", "decision_note", mode="before")
    @classmethod
    def _trim_fields(cls, value: object) -> object:
        return _strip_if_str(value)


class RejectAssistanceRequestInput(StrictModel):
    request_id: str = Field(min_length=1)
    decision_note: str | None = Field(default=None, min_length=1, max_length=500)

    @field_validator("request_id", "decision_note", mode="before")
    @classmethod
    def _trim_fields(cls, value: object) -> object:
        return _strip_if_str(value)


class RecordPaymentInput(StrictModel):
    request_id: str = Field(min_length=1)
    payment_reference: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("request_id", "payment_reference", mode="before")
    @classmethod
    def _trim_fields(cls, value: object) -> object:
        return _strip_if_str(value)


# ---------------------------------------------------------------------------
# MCP Tool Output Models (matching docs/SPEC.md Appendix)
# ---------------------------------------------------------------------------


class ListParticipantsOutput(StrictModel):
    participants: list[Participant]


class ListFundsOutput(StrictModel):
    funds: list[FundSummary]


class GetFundingSummaryOutput(StrictModel):
    nonprofit_id: str
    funds: list[FundSummary]
    totals: BalanceSummary


class CreateAssistanceRequestOutput(StrictModel):
    request: AssistanceRequest


class ListAssistanceRequestsOutput(StrictModel):
    requests: list[AssistanceRequest]


class GetAssistanceRequestOutput(StrictModel):
    request: AssistanceRequest


class ApproveAssistanceRequestOutput(StrictModel):
    request: AssistanceRequest
    fund: FundSummary


class RejectAssistanceRequestOutput(StrictModel):
    request: AssistanceRequest


class RecordPaymentOutput(StrictModel):
    request: AssistanceRequest
    fund: FundSummary
