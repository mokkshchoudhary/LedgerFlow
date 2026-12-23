from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    field_serializer,
    field_validator,
    model_validator,
)

Order = Annotated[
    str, StringConstraints(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")
]


def _utc_z(value):
    if isinstance(value, datetime):
        return value.astimezone(__import__("datetime").UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, list):
        return [_utc_z(item) for item in value]
    if isinstance(value, dict):
        return {key: _utc_z(item) for key, item in value.items()}
    return value


class ApiModel(BaseModel):
    @field_serializer("*", when_used="json")
    def serialize_utc_datetimes(self, value):
        return _utc_z(value)


class ErrorBody(ApiModel):
    code: str
    message: str
    correlation_id: str
    details: list[dict[str, str]] | None = None


class ErrorResponse(ApiModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "error": {
                        "code": "validation_error",
                        "message": "Request validation failed.",
                        "correlation_id": "cor_example",
                        "details": [{"field": "body.amount_minor", "code": "int_type"}],
                    }
                }
            ]
        }
    )
    error: ErrorBody


class PaymentRequest(ApiModel):
    model_config = ConfigDict(extra="forbid")
    order_reference: Order
    amount_minor: StrictInt = Field(ge=1, le=10_000_000_000, examples=[12500])
    currency: str = Field(pattern="^GBP$", examples=["GBP"])
    payment_method: str = Field(pattern="^sim_(success|decline)$", examples=["sim_success"])


class Health(ApiModel):
    status: str
    reason: str | None = None


class PaymentAccepted(ApiModel):
    payment_id: str
    operation_id: str
    status: str
    status_url: str


class PaymentSummary(ApiModel):
    id: str
    order_reference: str
    amount_minor: int
    currency: Literal["GBP"]
    fee_minor: int
    status: str
    created_at: datetime


class RedriveResult(ApiModel):
    dead_letter_id: str
    status: str


class OperationDetail(ApiModel):
    id: str
    payment_id: str | None
    provider_reference: str
    kind: str
    status: str
    amount_minor: int
    currency: Literal["GBP"]


class Pagination(ApiModel):
    limit: int = Field(default=25, ge=1, le=100)
    cursor: str | None = None


class FinancialAmount(ApiModel):
    model_config = ConfigDict(extra="forbid")
    amount_minor: StrictInt = Field(gt=0, le=10_000_000_000)


class PayoutDecision(ApiModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("reason")
    @classmethod
    def reject_blank_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("reason_required")
        return value.strip()


class ReconciliationActor(ApiModel):
    type: Literal["user", "api_key", "system"]
    id: str
    name: str


class StatementImportRequest(ApiModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["simulator", "csv"]
    period_start: datetime
    period_end: datetime
    revision: StrictInt | None = Field(default=None, ge=1)
    statement_identifier: str | None = Field(
        default=None, min_length=1, max_length=160, pattern=r"^[A-Za-z0-9._-]+$"
    )
    currency: str | None = Field(default=None, pattern="^GBP$")
    opening_balance_minor: StrictInt | None = Field(default=None, ge=-(2**63), le=2**63 - 1)
    closing_balance_minor: StrictInt | None = Field(default=None, ge=-(2**63), le=2**63 - 1)
    csv: str | None = Field(default=None, max_length=1_048_576)

    @model_validator(mode="after")
    def source_fields_match(self):
        if self.period_start.tzinfo is None or self.period_end.tzinfo is None:
            raise ValueError("period_timezone_required")
        if self.period_start >= self.period_end:
            raise ValueError("invalid_period")
        if self.source == "csv":
            if (
                self.revision is None
                or self.statement_identifier is None
                or self.currency is None
                or self.opening_balance_minor is None
                or self.closing_balance_minor is None
                or self.csv is None
            ):
                raise ValueError("csv_metadata_required")
        elif any(
            value is not None
            for value in (
                self.statement_identifier,
                self.currency,
                self.opening_balance_minor,
                self.closing_balance_minor,
                self.csv,
            )
        ):
            raise ValueError("simulator_import_has_extra_fields")
        return self


class StatementError(ApiModel):
    row: int | None = None
    code: str
    message: str


class StatementTotals(ApiModel):
    line_count: int
    opening_balance_minor: int
    closing_balance_minor: int
    lines_total_minor: int


class StatementImportResult(ApiModel):
    import_id: str
    status: Literal["queued", "running", "imported", "rejected", "failed"]
    existing: bool
    statement_id: str | None = None
    errors: list[StatementError]
    created_at: datetime
    completed_at: datetime | None = None


class ReconciliationRunRequest(ApiModel):
    model_config = ConfigDict(extra="forbid")
    statement_id: str = Field(min_length=5, max_length=40)


class ReconciliationRunAccepted(ApiModel):
    run_id: str
    status: Literal["queued", "running", "clean", "pending", "exceptions", "failed"]
    existing: bool


class StatementDryRun(ApiModel):
    valid: bool
    errors: list[StatementError]
    summary: StatementTotals | None = None


class StatementView(ApiModel):
    id: str
    statement_identifier: str
    revision: int
    status: Literal["pending", "imported", "rejected"]
    source: Literal["simulator", "csv"]
    currency: Literal["GBP"]
    opening_balance_minor: int
    closing_balance_minor: int
    period_start: datetime
    period_end: datetime
    checksum: str
    line_count: int
    imported_by: ReconciliationActor
    created_at: datetime
    superseded_by: str | None = None
    latest_run_id: str | None = None
    errors: list[StatementError]


class StatementPage(ApiModel):
    items: list[StatementView]
    next_cursor: str | None = None


class StatementLineView(ApiModel):
    row: int
    line_id: str
    operation_reference: str
    kind: str
    amount_minor: int
    currency: Literal["GBP"]
    effective_at: datetime


class StatementLinePage(ApiModel):
    items: list[StatementLineView]
    next_cursor: str | None = None


class StatementCompareRow(ApiModel):
    operation_reference: str
    kind: str
    left_amount_minor: int | None = None
    right_amount_minor: int | None = None
    change: Literal["same", "changed", "added", "removed"]


class StatementCompare(ApiModel):
    left: StatementView
    right: StatementView
    rows: list[StatementCompareRow]


MatchReason = Literal[
    "exact",
    "amount_mismatch",
    "missing_at_provider",
    "missing_locally",
    "duplicate",
    "timing_pending",
    "conflicting_identity",
]


class MatchCounts(ApiModel):
    exact: int
    amount_mismatch: int
    missing_at_provider: int
    missing_locally: int
    duplicate: int
    timing_pending: int
    conflicting_identity: int


class ReconciliationRunView(ApiModel):
    id: str
    statement_id: str
    statement_identifier: str
    statement_revision: int
    status: Literal["queued", "running", "clean", "pending", "exceptions", "failed"]
    created_at: datetime
    completed_at: datetime | None = None
    cutoff_at: datetime
    grace_seconds: int
    counts: MatchCounts
    provider_closing_minor: int
    application_closing_minor: int
    difference_minor: int
    unmatched_provider_minor: int
    unmatched_application_minor: int
    open_material_exceptions: int
    superseded: bool


class ReconciliationRunPage(ApiModel):
    items: list[ReconciliationRunView]
    next_cursor: str | None = None


class ReconciliationMatchView(ApiModel):
    operation_reference: str
    kind: str
    provider_amount_minor: int | None = None
    application_amount_minor: int | None = None
    difference_minor: int
    reason: MatchReason
    line_id: str | None = None
    journal_id: str | None = None
    exception_id: str | None = None


class ReconciliationMatchPage(ApiModel):
    items: list[ReconciliationMatchView]
    next_cursor: str | None = None


class ExceptionHistoryView(ApiModel):
    at: datetime
    actor: ReconciliationActor
    action: str
    note: str | None = None
    run_id: str | None = None


class ReconciliationResolution(ApiModel):
    reason: str
    evidence_run_id: str


class ReconciliationExceptionView(ApiModel):
    id: str
    run_id: str
    statement_id: str
    operation_reference: str
    kind: str
    reason: MatchReason
    material: bool
    provider_amount_minor: int | None = None
    application_amount_minor: int | None = None
    difference_minor: int
    status: Literal["open", "investigating", "resolved"]
    assigned_to: ReconciliationActor | None = None
    created_at: datetime
    resolved_at: datetime | None = None
    resolved_by: ReconciliationActor | None = None
    resolution: ReconciliationResolution | None = None
    evidence_run_id: str | None = None
    can_resolve: bool
    resolve_blocked_reason: str | None = None
    history: list[ExceptionHistoryView]


class ReconciliationExceptionPage(ApiModel):
    items: list[ReconciliationExceptionView]
    next_cursor: str | None = None


class ExceptionAssignment(ApiModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(min_length=5, max_length=40)


class ExceptionNote(ApiModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=2000)


class ExceptionResolution(ApiModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=500)
    evidence_run_id: str = Field(min_length=5, max_length=40)


class ReconciliationExport(ApiModel):
    run_id: str
    format: Literal["csv", "json"]


class SessionMembership(ApiModel):
    merchant_id: str
    merchant_name: str
    role: str
    permissions: list[str]
    is_demo_run: bool


class SessionUser(ApiModel):
    id: str
    username: str


class SessionView(ApiModel):
    user: SessionUser
    session_kind: Literal["standard", "showcase"]
    csrf_token: str
    memberships: list[SessionMembership]


class DemoCheck(ApiModel):
    name: str
    expected: str | int
    actual: str | int
    ok: bool


class DemoEvidenceLink(ApiModel):
    label: str
    href: str


class DemoEvent(ApiModel):
    at: datetime
    title: str
    detail: str | None = None


class DemoStepView(ApiModel):
    number: Literal[1, 2, 3, 4, 5, 6]
    key: Literal["charge", "retry", "refund", "reconcile", "payout", "prove"]
    title: str
    why: str
    status: Literal["locked", "ready", "running", "waiting", "passed", "failed"]
    checks: list[DemoCheck]
    events: list[DemoEvent]
    evidence: list[DemoEvidenceLink]


class DemoNextAction(ApiModel):
    step: int
    label: str
    detail: str
    required_role: Literal["operator", "reviewer"]
    can_act: bool
    blocked_reason: str | None = None


class DemoRunView(ApiModel):
    id: str
    scenario: str
    merchant_id: str
    merchant_name: str
    created_at: datetime
    status: Literal["in_progress", "passed", "failed"]
    next_action: DemoNextAction | None = None
    steps: list[DemoStepView]


class DemoEvidenceRun(ApiModel):
    id: str
    scenario: str
    status: Literal["in_progress", "passed", "failed"]
    merchant_id: str
    merchant_name: str
    created_at: datetime


class DemoEvidenceOrder(ApiModel):
    payment_id: str
    order_reference: str
    amount_minor: int
    currency: Literal["GBP"]
    fee_minor: int
    fee_rule: str
    status: str


class DemoEvidenceRequest(ApiModel):
    method: str
    action_path: str
    response_status: int
    response: dict[str, Any]
    key_redacted: bool
    created_at: datetime


class DemoEvidenceOperation(ApiModel):
    operation_id: str
    provider_reference: str
    kind: str
    amount_minor: int
    currency: Literal["GBP"]
    status: str
    provider_operation_id: str | None
    payment_id: str | None
    refund_id: str | None
    payout_id: str | None
    provider_effective_at: datetime | None
    provider_occurred_at: datetime | None


class DemoEvidenceOutboxEvent(ApiModel):
    event_id: str
    type: str
    operation_id: str | None
    published: bool
    attempt_count: int
    created_at: datetime


class DemoEvidenceHttpAttempt(ApiModel):
    operation_id: str
    channel: str
    attempt_no: int
    outcome: str
    http_status: int | None
    created_at: datetime


class DemoEvidenceCallbackReceipt(ApiModel):
    event_id: str
    delivery_id: str
    operation_id: str | None
    result: str
    created_at: datetime


class DemoEvidenceEvents(ApiModel):
    outbox: list[DemoEvidenceOutboxEvent]
    http_attempts: list[DemoEvidenceHttpAttempt]
    callback_receipts: list[DemoEvidenceCallbackReceipt]


class DemoEvidencePosting(ApiModel):
    account_id: str
    side: Literal["debit", "credit"]
    amount_minor: int
    currency: Literal["GBP"]


class DemoEvidenceJournal(ApiModel):
    journal_id: str
    operation_id: str
    event_reference: str
    currency: Literal["GBP"]
    created_at: datetime
    postings: list[DemoEvidencePosting]


class DemoEvidenceStatementLine(ApiModel):
    line_id: str
    operation_reference: str
    kind: str
    amount_minor: int
    currency: Literal["GBP"]
    effective_at: datetime


class DemoEvidenceStatement(ApiModel):
    statement_id: str
    statement_identifier: str
    revision: int
    source: str
    opening_balance_minor: int
    closing_balance_minor: int
    checksum: str
    period_start: datetime
    period_end: datetime
    lines: list[DemoEvidenceStatementLine]


class DemoEvidenceReconciliationRun(ApiModel):
    run_id: str
    statement_id: str
    status: str
    difference_minor: int
    open_material_exceptions: int


class DemoEvidenceStep(ApiModel):
    number: int
    key: Literal["charge", "retry", "refund", "reconcile", "payout", "prove"]
    status: Literal["locked", "ready", "running", "waiting", "passed", "failed"]
    checks: list[DemoCheck]
    events: list[dict[str, Any]]
    evidence: list[DemoEvidenceLink]


class DemoEvidenceProviderDelivery(ApiModel):
    delivery_id: str
    at: datetime
    status_code: int | None
    error: str | None


class DemoEvidenceProviderCallback(ApiModel):
    event_id: str
    type: str
    state: str
    deliveries: list[DemoEvidenceProviderDelivery]


class DemoEvidenceProviderOperation(ApiModel):
    reference: str
    provider_operation_id: str
    kind: str
    status: str
    failure_code: str | None
    amount_minor: int
    currency: Literal["GBP"]
    original_reference: str | None
    effective_at: datetime
    recorded_at: datetime
    attempt_count: int
    callbacks: list[DemoEvidenceProviderCallback]


class DemoEvidenceSanitization(ApiModel):
    credentials_included: bool
    session_tokens_included: bool
    api_keys_included: bool
    idempotency_keys_included: bool
    processor_admin_token_included: bool
    callback_signatures_included: bool


class DemoEvidenceBundle(ApiModel):
    schema_version: Literal[1]
    run: DemoEvidenceRun
    order: list[DemoEvidenceOrder]
    requests: list[DemoEvidenceRequest]
    operations: list[DemoEvidenceOperation]
    events: DemoEvidenceEvents
    journals: list[DemoEvidenceJournal]
    statements: list[DemoEvidenceStatement]
    reconciliation_runs: list[DemoEvidenceReconciliationRun]
    steps: list[DemoEvidenceStep]
    sanitization: DemoEvidenceSanitization
    processor_inspector: list[DemoEvidenceProviderOperation]


class DemoRunPage(ApiModel):
    items: list[DemoRunView]
    next_cursor: str | None


class TimelineLink(ApiModel):
    kind: Literal["payment", "refund", "payout", "journal", "exception", "statement"]
    id: str


class TimelineEntry(ApiModel):
    id: str
    at: datetime
    type: Literal[
        "command",
        "publish",
        "http_attempt",
        "provider_result",
        "callback",
        "redelivery",
        "state",
        "journal",
        "decision",
        "investigation",
    ]
    title: str
    detail: str | None = None
    outcome: Literal["ok", "waiting", "failed", "ignored"] | None = None
    link: TimelineLink | None = None


class RefundableBreakdown(ApiModel):
    captured_minor: int
    refunded_minor: int
    pending_minor: int
    refundable_minor: int
    merchant_available_minor: int
    max_request_minor: int
    blocked_reason: str | None = None


class ReservationView(ApiModel):
    status: str
    amount_minor: int
    changed_at: datetime | None = None


class RefundView(ApiModel):
    refund_id: str
    payment_id: str
    order_reference: str
    amount_minor: int
    currency: Literal["GBP"]
    status: str
    created_at: datetime
    operation_id: str | None = None
    provider_reference: str | None = None
    requested_by: ReconciliationActor
    reservation: ReservationView | None = None
    journal_id: str | None = None
    failure_code: str | None = None
    timeline: list[TimelineEntry]


class RefundPageView(ApiModel):
    items: list[RefundView]
    next_cursor: str | None


class PayoutView(ApiModel):
    payout_id: str
    amount_minor: int
    currency: Literal["GBP"]
    status: str
    created_at: datetime
    expires_at: datetime | None = None
    operation_id: str | None = None
    provider_reference: str | None = None
    requested_by: ReconciliationActor
    decided_by: ReconciliationActor | None = None
    decided_at: datetime | None = None
    decision_reason: str | None = None
    reservation: ReservationView | None = None
    journal_id: str | None = None
    failure_code: str | None = None
    can_decide: bool
    decide_blocked_reason: str | None = None
    timeline: list[TimelineEntry]


class PayoutPageView(ApiModel):
    items: list[PayoutView]
    next_cursor: str | None


class PaymentSummaryView(PaymentSummary):
    operation_id: str | None = None
    provider_reference: str | None = None
    refunded_minor: int
    refundable_minor: int


class PaymentPageView(ApiModel):
    items: list[PaymentSummaryView]
    next_cursor: str | None


class PaymentEffect(ApiModel):
    http_attempts: int
    provider_operations: int
    callbacks_received: int
    duplicates_ignored: int
    journals: int
    explanation: str


class PaymentDetailView(PaymentSummaryView):
    fee_rule: str
    journal_id: str | None = None
    retry_risk_reason: str | None = None
    refundable: RefundableBreakdown
    refunds: list[RefundView]
    effect: PaymentEffect
    timeline: list[TimelineEntry]


class OverviewFlows(ApiModel):
    gross_captured_minor: int
    refunded_minor: int
    fees_minor: int
    paid_out_minor: int
    capture_count: int
    refund_count: int
    payout_count: int


class OverviewBalances(ApiModel):
    payable_minor: int
    reserved_minor: int
    available_minor: int
    clearing_minor: int
    revenue_minor: int


class OverviewPending(ApiModel):
    operations: int
    unknown: int
    awaiting_approval: int


class OverviewDaily(ApiModel):
    date: str
    captured_minor: int
    refunded_minor: int
    paid_out_minor: int


class NextAction(ApiModel):
    code: str
    severity: Literal["info", "warning", "critical"]
    title: str
    detail: str
    count: int
    href: str


class OverviewPeriod(ApiModel):
    start: datetime = Field(alias="from")
    end: datetime = Field(alias="to")


class OpenExceptions(ApiModel):
    count: int
    absolute_minor: int


class OverviewView(ApiModel):
    period: OverviewPeriod
    as_of: datetime
    flows: OverviewFlows
    balances: OverviewBalances
    pending: OverviewPending
    open_exceptions: OpenExceptions
    daily: list[OverviewDaily]
    next_actions: list[NextAction]


class PayoutHoldView(ApiModel):
    held: bool
    reason: str | None = None
    open_exceptions: int


class BalanceContract(ApiModel):
    currency: Literal["GBP"]
    payable_minor: int
    reserved_minor: int
    available_minor: int
    clearing_minor: int
    revenue_minor: int
    as_of: datetime
    payout_hold: PayoutHoldView


class AccountBalanceView(ApiModel):
    id: str
    code: str
    account_type: str
    currency: Literal["GBP"]
    debit_minor: int
    credit_minor: int
    balance_minor: int


class AccountList(ApiModel):
    as_of: datetime
    items: list[AccountBalanceView]


class AccountPostingView(ApiModel):
    posting_id: str
    journal_id: str
    event_reference: str
    kind: str
    side: Literal["debit", "credit"]
    amount_minor: int
    running_balance_minor: int
    created_at: datetime


class AccountPostingPage(ApiModel):
    items: list[AccountPostingView]
    next_cursor: str | None


class JournalSource(ApiModel):
    kind: Literal["payment", "refund", "payout"]
    id: str


class JournalSummaryView(ApiModel):
    id: str
    operation_id: str
    event_reference: str
    kind: str
    currency: Literal["GBP"]
    total_minor: int
    created_at: datetime
    source: JournalSource


class JournalPageView(ApiModel):
    items: list[JournalSummaryView]
    next_cursor: str | None


class JournalPostingView(ApiModel):
    account_id: str
    account_code: str
    account_type: str
    side: Literal["debit", "credit"]
    amount_minor: int


class JournalDetailView(JournalSummaryView):
    postings: list[JournalPostingView]


class TrialBalanceRow(ApiModel):
    code: str
    account_type: str
    debit_minor: int
    credit_minor: int
    balance_minor: int


class TrialBalanceView(ApiModel):
    as_of: datetime
    rows: list[TrialBalanceRow]
    total_debit_minor: int
    total_credit_minor: int
    balanced: bool
    journal_count: int
    posting_count: int


class QueueView(ApiModel):
    name: str
    purpose: str
    messages: int | None = None
    available: bool


class ActivityItem(ApiModel):
    operation_id: str
    kind: str
    status: str
    provider_reference: str
    amount_minor: int
    age_seconds: int
    attempts: int
    next_check_at: datetime | None = None
    reason: str | None = None
    href: str


class InvariantFailure(ApiModel):
    code: str
    detail: str


class OutboxStatus(ApiModel):
    pending: int
    oldest_seconds: int | None = None


class OperationCounts(ApiModel):
    processing: int
    unknown: int
    needs_attention: int


class InvariantStatus(ApiModel):
    checked_at: datetime
    ok: bool
    failures: list[InvariantFailure]


class ActivityView(ApiModel):
    as_of: datetime
    outbox: OutboxStatus
    queues: list[QueueView]
    operations: OperationCounts
    items: list[ActivityItem]
    invariants: InvariantStatus


class DeadLetterViewV2(ApiModel):
    id: str
    event_id: str
    operation_id: str | None = None
    reason: str
    attempts: int
    created_at: datetime
    redriven_at: datetime | None = None
    redriven_by: ReconciliationActor | None = None
    redrive_blocked_reason: str | None = None


class DeadLetterPageV2(ApiModel):
    items: list[DeadLetterViewV2]
    next_cursor: str | None


class DeadLetterRedriveBody(ApiModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)


class MemberCreate(ApiModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=120)
    role: str = Field(pattern="^(owner|operator|reviewer|viewer)$")


class MemberChange(ApiModel):
    model_config = ConfigDict(extra="forbid")
    role: str = Field(pattern="^(owner|operator|reviewer|viewer)$")


class MemberView(ApiModel):
    user_id: str
    username: str
    role: str
    created_at: datetime


class MemberPage(ApiModel):
    items: list[MemberView]
    next_cursor: str | None


class MemberCreateResult(MemberView):
    initial_password: str | None = None


class MemberRemovalResult(ApiModel):
    user_id: str
    status: str


class ApiKeyActionResult(ApiModel):
    id: str
    status: str


class ApiKeyCreate(ApiModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(min_length=1, max_length=120)
    scopes: list[str] = Field(min_length=1, max_length=12)


class ApiKeyView(ApiModel):
    id: str
    label: str
    prefix: str
    scopes: list[str]
    created_at: datetime
    created_by: ReconciliationActor | None = None
    revoked_at: datetime | None = None


class ApiKeyPage(ApiModel):
    items: list[ApiKeyView]
    next_cursor: str | None


class ApiKeyResult(ApiKeyView):
    secret: str


class AuditView(ApiModel):
    id: str
    at: datetime
    actor: ReconciliationActor
    action: str
    object_type: str
    object_id: str
    reason: str | None = None
    correlation_id: str
    details: dict[str, Any]


class AuditPage(ApiModel):
    items: list[AuditView]
    next_cursor: str | None
