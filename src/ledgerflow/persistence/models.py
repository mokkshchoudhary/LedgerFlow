"""Application persistence metadata."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "ix": "ix_%(table_name)s_%(column_0_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
        }
    )


class Organisation(Base):
    __tablename__ = "organisations"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Merchant(Base):
    __tablename__ = "merchants"
    __table_args__ = (
        UniqueConstraint("id", "organisation_id", name="uq_merchants_id_org"),
        ForeignKeyConstraint(["organisation_id"], ["organisations.id"]),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    is_demo_run: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"], ["merchants.id", "merchants.organisation_id"]
        ),
        ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], name="fk_api_keys_created_by_user_id_users"
        ),
        UniqueConstraint("key_digest", name="uq_api_keys_digest"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    label: Mapped[str] = mapped_column(String(120), nullable=False, default="Legacy key")
    prefix: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    key_digest: Mapped[bytes] = mapped_column(LargeBinary(32), nullable=False)
    scopes: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    created_by_user_id: Mapped[str | None] = mapped_column(String(40))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Payment(Base):
    __tablename__ = "payments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"], ["merchants.id", "merchants.organisation_id"]
        ),
        UniqueConstraint("merchant_id", "order_reference", name="uq_payments_merchant_order"),
        UniqueConstraint(
            "id", "merchant_id", "organisation_id", "currency", name="uq_payments_scope_currency"
        ),
        CheckConstraint("amount_minor BETWEEN 1 AND 10000000000", name="ck_payments_amount_range"),
        CheckConstraint("fee_minor >= 0", name="ck_payments_fee_nonnegative"),
        CheckConstraint("currency = 'GBP'", name="ck_payments_gbp"),
        CheckConstraint(
            "status IN ('accepted','processing','unknown','succeeded','failed')",
            name="ck_payments_status",
        ),
        Index("ix_payments_merchant_created_id", "merchant_id", "created_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    order_reference: Mapped[str] = mapped_column(String(100), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    payment_method: Mapped[str] = mapped_column(String(32), nullable=False)
    fee_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    fee_rule: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="accepted")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Operation(Base):
    __tablename__ = "operations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["payment_id", "merchant_id", "organisation_id", "currency"],
            [
                "payments.id",
                "payments.merchant_id",
                "payments.organisation_id",
                "payments.currency",
            ],
        ),
        ForeignKeyConstraint(
            ["refund_id", "merchant_id", "organisation_id", "currency"],
            ["refunds.id", "refunds.merchant_id", "refunds.organisation_id", "refunds.currency"],
            name="fk_operations_refund_scope_currency",
        ),
        ForeignKeyConstraint(
            ["payout_id", "merchant_id", "organisation_id", "currency"],
            ["payouts.id", "payouts.merchant_id", "payouts.organisation_id", "payouts.currency"],
            name="fk_operations_payout_scope_currency",
        ),
        ForeignKeyConstraint(
            ["requested_by_user_id"], ["users.id"], name="fk_operations_requested_by_user_id_users"
        ),
        ForeignKeyConstraint(
            ["requested_by_key_id"],
            ["api_keys.id"],
            name="fk_operations_requested_by_key_id_api_keys",
        ),
        UniqueConstraint("provider_reference", name="uq_operations_provider_reference"),
        UniqueConstraint("id", "merchant_id", "organisation_id", name="uq_operations_scope"),
        UniqueConstraint(
            "id", "merchant_id", "organisation_id", "currency", name="uq_operations_scope_currency"
        ),
        CheckConstraint("kind IN ('capture','refund','payout')", name="ck_operations_kind"),
        CheckConstraint(
            "(kind='capture' AND payment_id IS NOT NULL AND refund_id IS NULL AND payout_id IS NULL) OR "  # noqa: E501
            "(kind='refund' AND payment_id IS NULL AND refund_id IS NOT NULL AND payout_id IS NULL) OR "  # noqa: E501
            "(kind='payout' AND payment_id IS NULL AND refund_id IS NULL AND payout_id IS NOT NULL)",  # noqa: E501
            name="ck_operations_parent_kind",
        ),
        CheckConstraint(
            "status IN ('accepted','processing','unknown','succeeded','failed')",
            name="ck_operations_status",
        ),
        CheckConstraint(
            "amount_minor BETWEEN 1 AND 10000000000", name="ck_operations_amount_range"
        ),
        CheckConstraint("currency = 'GBP'", name="ck_operations_gbp"),
        Index("ix_operations_recheck_due", "next_check_at", "recheck_lease_until"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    payment_id: Mapped[str | None] = mapped_column(String(40))
    refund_id: Mapped[str | None] = mapped_column(String(40))
    payout_id: Mapped[str | None] = mapped_column(String(40))
    requested_by_user_id: Mapped[str | None] = mapped_column(String(40))
    requested_by_key_id: Mapped[str | None] = mapped_column(String(40))
    provider_reference: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_operation_id: Mapped[str | None] = mapped_column(String(80))
    provider_effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recheck_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recheck_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    needs_attention: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="accepted")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"], ["merchants.id", "merchants.organisation_id"]
        ),
        UniqueConstraint(
            "merchant_id", "method", "action_path", "key", name="uq_idempotency_scope_key"
        ),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    method: Mapped[str] = mapped_column(String(12), nullable=False)
    action_path: Mapped[str] = mapped_column(String(255), nullable=False)
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    fingerprint: Mapped[bytes] = mapped_column(LargeBinary(32), nullable=False)
    response_status: Mapped[int] = mapped_column(Integer, nullable=False)
    response_body: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"], ["merchants.id", "merchants.organisation_id"]
        ),
        UniqueConstraint("id", "merchant_id", "currency", name="uq_accounts_scope_currency"),
        UniqueConstraint("merchant_id", "currency", "code", name="uq_accounts_merchant_code"),
        CheckConstraint("currency = 'GBP'", name="ck_accounts_gbp"),
        CheckConstraint(
            "code IN ('provider_clearing','merchant_payable','platform_fee_revenue')",
            name="ck_accounts_code",
        ),
        CheckConstraint("account_type IN ('asset','liability','revenue')", name="ck_accounts_type"),
        CheckConstraint("lock_version = 0", name="ck_accounts_lock_version_zero"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    code: Mapped[str] = mapped_column(String(40), nullable=False)
    account_type: Mapped[str] = mapped_column(String(20), nullable=False)
    lock_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )


class Journal(Base):
    __tablename__ = "journals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["operation_id", "merchant_id", "organisation_id", "currency"],
            [
                "operations.id",
                "operations.merchant_id",
                "operations.organisation_id",
                "operations.currency",
            ],
        ),
        UniqueConstraint("operation_id", name="uq_journals_operation"),
        UniqueConstraint("id", "merchant_id", "currency", name="uq_journals_scope_currency"),
        CheckConstraint("currency = 'GBP'", name="ck_journals_gbp"),
        Index("ix_journals_merchant_created_id", "merchant_id", "created_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    event_reference: Mapped[str] = mapped_column(String(100), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    finalised: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Posting(Base):
    __tablename__ = "postings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["journal_id", "merchant_id", "currency"],
            ["journals.id", "journals.merchant_id", "journals.currency"],
        ),
        ForeignKeyConstraint(
            ["account_id", "merchant_id", "currency"],
            ["accounts.id", "accounts.merchant_id", "accounts.currency"],
        ),
        CheckConstraint("amount_minor > 0", name="ck_postings_amount_positive"),
        CheckConstraint("side IN ('debit','credit')", name="ck_postings_side"),
        CheckConstraint("currency = 'GBP'", name="ck_postings_gbp"),
        Index("ix_postings_journal", "journal_id"),
        Index("ix_postings_account_created", "account_id", "created_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    journal_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    account_id: Mapped[str] = mapped_column(String(40), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    side: Mapped[str] = mapped_column(String(6), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["operation_id", "merchant_id", "organisation_id"],
            ["operations.id", "operations.merchant_id", "operations.organisation_id"],
        ),
        UniqueConstraint("event_id"),
        Index(
            "ix_outbox_unpublished_created",
            "created_at",
            postgresql_where=text("published_at IS NULL"),
        ),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(40), nullable=False)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(40))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(String(120))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InboxEvent(Base):
    __tablename__ = "inbox_events"
    __table_args__ = (
        UniqueConstraint("consumer", "event_id", name="uq_inbox_consumer_event"),
        Index("ix_inbox_events_lease", "state", "lease_until"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    consumer: Mapped[str] = mapped_column(String(80), nullable=False)
    event_id: Mapped[str] = mapped_column(String(40), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DeliveryAttempt(Base):
    __tablename__ = "delivery_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["operation_id", "merchant_id", "organisation_id"],
            ["operations.id", "operations.merchant_id", "operations.organisation_id"],
            name="fk_delivery_attempts_operation_scope",
        ),
        UniqueConstraint(
            "operation_id", "channel", "attempt_no", name="uq_delivery_attempt_operation_channel_no"
        ),
        CheckConstraint("attempt_no > 0", name="ck_delivery_attempts_number_positive"),
        CheckConstraint(
            "outcome IN ('started','http_response','http_error','network_error',"
            "'invalid_response','rejected','identity_mismatch','accepted','applied','duplicate',"
            "'stale','investigation')",
            name="ck_delivery_attempts_outcome",
        ),
        Index("ix_delivery_attempts_operation", "operation_id", "channel", "attempt_no"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    channel: Mapped[str] = mapped_column(String(24), nullable=False)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CallbackReceipt(Base):
    __tablename__ = "callback_receipts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["operation_id", "merchant_id", "organisation_id"],
            ["operations.id", "operations.merchant_id", "operations.organisation_id"],
            name="fk_callback_receipts_operation_scope",
        ),
        UniqueConstraint("delivery_id", name="uq_callback_delivery"),
        CheckConstraint(
            "result IN ('accepted','applied','duplicate','stale','investigation',"
            "'identity_mismatch','rejected')",
            name="ck_callback_receipts_result",
        ),
        Index("ix_callback_receipts_operation", "operation_id", "created_at"),
        Index("ix_callback_receipts_event", "event_id"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(80), nullable=False)
    delivery_id: Mapped[str] = mapped_column(String(80), nullable=False)
    operation_id: Mapped[str | None] = mapped_column(String(40))
    merchant_id: Mapped[str | None] = mapped_column(String(40))
    organisation_id: Mapped[str | None] = mapped_column(String(40))
    result: Mapped[str] = mapped_column(String(40), nullable=False)
    receipt_metadata: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DeadLetter(Base):
    __tablename__ = "dead_letters"
    __table_args__ = (
        ForeignKeyConstraint(
            ["operation_id", "merchant_id", "organisation_id"],
            ["operations.id", "operations.merchant_id", "operations.organisation_id"],
            name="fk_dead_letters_operation_scope",
        ),
        UniqueConstraint("event_id", "reason", name="uq_dead_letters_event_reason"),
        CheckConstraint(
            "redriven_at IS NULL OR redriven_at >= created_at",
            name="ck_dead_letters_redrive_time",
        ),
        Index("ix_dead_letters_operation", "operation_id", "created_at"),
        Index("ix_dead_letters_due_redrive", "redriven_at", "created_at"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(40), nullable=False)
    operation_id: Mapped[str | None] = mapped_column(String(40))
    merchant_id: Mapped[str | None] = mapped_column(String(40))
    organisation_id: Mapped[str | None] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(String(80), nullable=False)
    envelope: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    redriven_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Investigation(Base):
    __tablename__ = "investigations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["operation_id", "merchant_id", "organisation_id"],
            ["operations.id", "operations.merchant_id", "operations.organisation_id"],
            name="fk_investigations_operation_scope",
        ),
        UniqueConstraint("operation_id", "reason", name="uq_investigations_operation_reason"),
        Index("ix_investigations_operation", "operation_id", "created_at"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    reason: Mapped[str] = mapped_column(String(80), nullable=False)
    facts: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"], ["merchants.id", "merchants.organisation_id"]
        ),
        CheckConstraint("actor_type IN ('api_key','user','system')", name="audit_actor_type"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    object_type: Mapped[str] = mapped_column(String(40), nullable=False)
    object_id: Mapped[str] = mapped_column(String(40), nullable=False)
    correlation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StatementVersion(Base):
    """Immutable imported view of one processor settlement statement revision."""

    __tablename__ = "statement_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_statement_version_merchant_tenant",
        ),
        ForeignKeyConstraint(
            ["imported_by_user_id"], ["users.id"], name="fk_statement_version_import_user"
        ),
        UniqueConstraint(
            "merchant_id", "statement_identifier", "revision", name="uq_statement_revision"
        ),
        UniqueConstraint(
            "merchant_id",
            "currency",
            "period_start",
            "period_end",
            "checksum",
            "opening_balance_minor",
            name="uq_statement_coverage_checksum",
        ),
        UniqueConstraint("id", "merchant_id", name="uq_statement_scope"),
        ForeignKeyConstraint(
            ["superseded_by", "merchant_id"],
            ["statement_versions.id", "statement_versions.merchant_id"],
            name="fk_statement_superseded_scope",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["latest_run_id", "merchant_id"],
            ["reconciliation_runs.id", "reconciliation_runs.merchant_id"],
            name="fk_statement_latest_run_scope",
            use_alter=True,
        ),
        CheckConstraint("revision > 0", name="ck_statement_revision_positive"),
        CheckConstraint("status IN ('pending','imported','rejected')", name="ck_statement_status"),
        CheckConstraint(
            "imported_by_type IN ('user','api_key','system')", name="ck_statement_actor_type"
        ),
        CheckConstraint("currency = 'GBP'", name="ck_statement_currency_gbp"),
        CheckConstraint("period_start < period_end", name="ck_statement_period"),
        CheckConstraint(
            "opening_balance_minor BETWEEN -9223372036854775808 AND 9223372036854775807",
            name="ck_statement_opening_range",
        ),
        CheckConstraint(
            "closing_balance_minor BETWEEN -9223372036854775808 AND 9223372036854775807",
            name="ck_statement_closing_range",
        ),
        CheckConstraint("source IN ('simulator','csv')", name="ck_statement_source"),
        Index("ix_statement_versions_merchant_created", "merchant_id", "created_at", "id"),
        Index("ix_statement_versions_latest", "merchant_id", "statement_identifier", "revision"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    statement_identifier: Mapped[str] = mapped_column(String(160), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="imported")
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    opening_balance_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    closing_balance_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    line_count: Mapped[int] = mapped_column(Integer, nullable=False)
    imported_by_type: Mapped[str] = mapped_column(String(20), nullable=False)
    imported_by_id: Mapped[str] = mapped_column(String(40), nullable=False)
    imported_by_user_id: Mapped[str | None] = mapped_column(String(40))
    superseded_by: Mapped[str | None] = mapped_column(String(40))
    latest_run_id: Mapped[str | None] = mapped_column(String(40))
    errors: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StatementLine(Base):
    __tablename__ = "statement_lines"
    __table_args__ = (
        ForeignKeyConstraint(
            ["statement_version_id", "merchant_id"],
            ["statement_versions.id", "statement_versions.merchant_id"],
            name="fk_statement_line_statement_scope",
        ),
        UniqueConstraint("id", "merchant_id", name="uq_statement_line_scope"),
        UniqueConstraint("statement_version_id", "row_number", name="uq_statement_line_row"),
        UniqueConstraint("statement_version_id", "line_id", name="uq_statement_line_id"),
        CheckConstraint("row_number >= 2", name="ck_statement_line_row_number"),
        CheckConstraint("kind IN ('capture','refund','payout')", name="ck_statement_line_kind"),
        CheckConstraint(
            "amount_minor BETWEEN -10000000000 AND 10000000000 AND amount_minor <> 0",
            name="ck_statement_line_amount_range",
        ),
        CheckConstraint("currency = 'GBP'", name="ck_statement_line_currency_gbp"),
        Index("ix_statement_lines_reference", "statement_version_id", "operation_reference"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    statement_version_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    line_id: Mapped[str] = mapped_column(String(120), nullable=False)
    operation_reference: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["statement_version_id", "merchant_id"],
            ["statement_versions.id", "statement_versions.merchant_id"],
            name="fk_reconciliation_run_statement_scope",
        ),
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_reconciliation_run_merchant_tenant",
        ),
        UniqueConstraint("id", "merchant_id", name="uq_reconciliation_run_scope"),
        UniqueConstraint(
            "id", "merchant_id", "organisation_id", name="uq_reconciliation_run_tenant_scope"
        ),
        CheckConstraint(
            "status IN ('queued','running','clean','pending','exceptions','failed')",
            name="ck_reconciliation_run_status",
        ),
        CheckConstraint("grace_seconds BETWEEN 0 AND 86400", name="ck_reconciliation_grace"),
        Index("ix_reconciliation_runs_due", "status", "next_recheck_at", "id"),
        Index("ix_reconciliation_runs_merchant_created", "merchant_id", "created_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    statement_version_id: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    created_by_type: Mapped[str] = mapped_column(String(20), nullable=False)
    created_by_id: Mapped[str] = mapped_column(String(40), nullable=False)
    cutoff_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    grace_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=300)
    input_fingerprint: Mapped[str | None] = mapped_column(String(64))
    grace_pending_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    counts: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False, default=dict)
    provider_closing_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    application_closing_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    difference_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    unmatched_provider_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    unmatched_application_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    open_material_exceptions: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_recheck_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReconciliationMatch(Base):
    __tablename__ = "reconciliation_matches"
    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id", "merchant_id"],
            ["reconciliation_runs.id", "reconciliation_runs.merchant_id"],
            name="fk_reconciliation_match_run_scope",
        ),
        ForeignKeyConstraint(
            ["statement_line_id", "merchant_id"],
            ["statement_lines.id", "statement_lines.merchant_id"],
            name="fk_reconciliation_match_line_scope",
        ),
        ForeignKeyConstraint(
            ["journal_id", "merchant_id", "currency"],
            ["journals.id", "journals.merchant_id", "journals.currency"],
            name="fk_reconciliation_match_journal_scope",
        ),
        ForeignKeyConstraint(
            ["exception_id", "merchant_id"],
            ["reconciliation_exceptions.id", "reconciliation_exceptions.merchant_id"],
            name="fk_reconciliation_match_exception_scope",
            deferrable=True,
            initially="DEFERRED",
            use_alter=True,
        ),
        UniqueConstraint("run_id", "match_key", name="uq_reconciliation_match_key"),
        UniqueConstraint("id", "merchant_id", name="uq_reconciliation_match_scope"),
        CheckConstraint(
            "reason IN ('exact','amount_mismatch','missing_at_provider',"
            "'missing_locally','duplicate','timing_pending','conflicting_identity')",
            name="ck_reconciliation_match_reason",
        ),
        Index("ix_reconciliation_matches_run_reason", "run_id", "reason", "id"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    match_key: Mapped[str] = mapped_column(String(240), nullable=False)
    operation_reference: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    provider_amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    application_amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    difference_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    statement_line_id: Mapped[str | None] = mapped_column(String(40))
    line_id: Mapped[str | None] = mapped_column(String(120))
    journal_id: Mapped[str | None] = mapped_column(String(40))
    material: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    exception_id: Mapped[str | None] = mapped_column(String(40))


class ReconciliationException(Base):
    __tablename__ = "reconciliation_exceptions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id", "merchant_id", "organisation_id"],
            [
                "reconciliation_runs.id",
                "reconciliation_runs.merchant_id",
                "reconciliation_runs.organisation_id",
            ],
            name="fk_reconciliation_exception_run_scope",
        ),
        ForeignKeyConstraint(
            ["statement_version_id", "merchant_id"],
            ["statement_versions.id", "statement_versions.merchant_id"],
            name="fk_reconciliation_exception_statement_scope",
        ),
        ForeignKeyConstraint(
            ["match_id", "merchant_id"],
            ["reconciliation_matches.id", "reconciliation_matches.merchant_id"],
            name="fk_reconciliation_exception_match_scope",
        ),
        ForeignKeyConstraint(
            ["last_seen_run_id", "merchant_id"],
            ["reconciliation_runs.id", "reconciliation_runs.merchant_id"],
            name="fk_reconciliation_exception_last_run_scope",
        ),
        ForeignKeyConstraint(
            ["evidence_run_id", "merchant_id"],
            ["reconciliation_runs.id", "reconciliation_runs.merchant_id"],
            name="fk_reconciliation_exception_evidence_run_scope",
        ),
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_reconciliation_exception_merchant_tenant",
        ),
        ForeignKeyConstraint(
            ["assigned_to_user_id"], ["users.id"], name="fk_reconciliation_exception_assignee"
        ),
        ForeignKeyConstraint(
            ["resolved_by_user_id"], ["users.id"], name="fk_reconciliation_exception_resolver"
        ),
        UniqueConstraint("id", "merchant_id", name="uq_reconciliation_exception_scope"),
        CheckConstraint(
            "status IN ('open','investigating','resolved')",
            name="ck_reconciliation_exception_status",
        ),
        Index("ix_reconciliation_exceptions_hold", "merchant_id", "material", "status"),
        Index("ix_reconciliation_exceptions_merchant_created", "merchant_id", "created_at", "id"),
        Index(
            "uq_reconciliation_exception_open_reference_kind",
            "merchant_id",
            "operation_reference",
            "kind",
            unique=True,
            postgresql_where=text("status IN ('open','investigating')"),
        ),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    run_id: Mapped[str] = mapped_column(String(40), nullable=False)
    statement_version_id: Mapped[str] = mapped_column(String(40), nullable=False)
    match_id: Mapped[str | None] = mapped_column(String(40))
    last_seen_run_id: Mapped[str] = mapped_column(String(40), nullable=False)
    operation_reference: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    material: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    provider_amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    application_amount_minor: Mapped[int | None] = mapped_column(BigInteger)
    difference_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open")
    assigned_to_user_id: Mapped[str | None] = mapped_column(String(40))
    resolved_by_user_id: Mapped[str | None] = mapped_column(String(40))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_reason: Mapped[str | None] = mapped_column(Text)
    evidence_run_id: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReconciliationExceptionHistory(Base):
    __tablename__ = "reconciliation_exception_history"
    __table_args__ = (
        ForeignKeyConstraint(
            ["exception_id", "merchant_id"],
            ["reconciliation_exceptions.id", "reconciliation_exceptions.merchant_id"],
            name="fk_reconciliation_history_exception_scope",
        ),
        ForeignKeyConstraint(
            ["run_id", "merchant_id"],
            ["reconciliation_runs.id", "reconciliation_runs.merchant_id"],
            name="fk_reconciliation_history_run_scope",
        ),
        ForeignKeyConstraint(
            ["evidence_run_id", "merchant_id"],
            ["reconciliation_runs.id", "reconciliation_runs.merchant_id"],
            name="fk_reconciliation_history_evidence_run_scope",
        ),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    exception_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    run_id: Mapped[str | None] = mapped_column(String(40))
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    evidence_run_id: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StatementImportJob(Base):
    __tablename__ = "statement_imports"
    __table_args__ = (
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_statement_import_merchant_tenant",
        ),
        ForeignKeyConstraint(
            ["statement_id", "merchant_id"],
            ["statement_versions.id", "statement_versions.merchant_id"],
            name="fk_statement_import_statement_scope",
        ),
        ForeignKeyConstraint(
            ["imported_by_user_id"], ["users.id"], name="fk_statement_import_user"
        ),
        CheckConstraint("source IN ('csv','simulator')", name="ck_statement_import_source"),
        CheckConstraint(
            "status IN ('queued','running','imported','rejected','failed')",
            name="ck_statement_import_status",
        ),
        Index("ix_statement_imports_due", "status", "lease_until", "created_at", "id"),
        Index("ix_statement_imports_merchant_created", "merchant_id", "created_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    requested_revision: Mapped[int | None] = mapped_column(Integer)
    statement_identifier: Mapped[str | None] = mapped_column(String(160))
    currency: Mapped[str | None] = mapped_column(String(3))
    opening_balance_minor: Mapped[int | None] = mapped_column(BigInteger)
    closing_balance_minor: Mapped[int | None] = mapped_column(BigInteger)
    csv_text: Mapped[str | None] = mapped_column(Text)
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(40), nullable=False)
    imported_by_user_id: Mapped[str | None] = mapped_column(String(40))
    correlation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    existing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    statement_id: Mapped[str | None] = mapped_column(String(40))
    errors: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    username: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("user_id", "merchant_id", name="uq_membership_user_merchant"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_memberships_user_id_users"),
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"], ["merchants.id", "merchants.organisation_id"]
        ),
        CheckConstraint(
            "role IN ('owner','operator','reviewer','viewer')", name="ck_membership_role"
        ),
        Index("ix_memberships_merchant_role", "merchant_id", "role", "revoked_at"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class UserSession(Base):
    __tablename__ = "user_sessions"
    __table_args__ = (
        UniqueConstraint("token_digest", name="uq_user_session_digest"),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_user_sessions_user_id_users"),
        Index("ix_user_sessions_user_expiry", "user_id", "expires_at", "revoked_at"),
        CheckConstraint("session_kind IN ('standard','showcase')", name="ck_user_session_kind"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(40), nullable=False)
    token_digest: Mapped[bytes] = mapped_column(LargeBinary(32), nullable=False)
    csrf_digest: Mapped[bytes] = mapped_column(LargeBinary(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    session_kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default="standard", server_default="standard"
    )


class DemoRun(Base):
    __tablename__ = "demo_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"], ["merchants.id", "merchants.organisation_id"]
        ),
        ForeignKeyConstraint(["operator_user_id"], ["users.id"]),
        ForeignKeyConstraint(["reviewer_user_id"], ["users.id"]),
        ForeignKeyConstraint(["created_by_user_id"], ["users.id"]),
        CheckConstraint("scenario = 'lost-response'", name="ck_demo_scenario"),
        CheckConstraint("status IN ('in_progress','passed','failed')", name="ck_demo_run_status"),
        UniqueConstraint("merchant_id", name="uq_demo_run_merchant"),
        UniqueConstraint("id", "merchant_id", name="uq_demo_run_scope"),
        Index("ix_demo_runs_created", "created_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    scenario: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="in_progress")
    created_by_user_id: Mapped[str] = mapped_column(String(40), nullable=False)
    operator_user_id: Mapped[str] = mapped_column(String(40), nullable=False)
    reviewer_user_id: Mapped[str] = mapped_column(String(40), nullable=False)
    references: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DemoStep(Base):
    __tablename__ = "demo_steps"
    __table_args__ = (
        ForeignKeyConstraint(["run_id", "merchant_id"], ["demo_runs.id", "demo_runs.merchant_id"]),
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_demo_steps_merchant_tenant",
        ),
        UniqueConstraint("run_id", "number", name="uq_demo_step_number"),
        CheckConstraint("number BETWEEN 1 AND 6", name="ck_demo_step_number"),
        CheckConstraint(
            "status IN ('locked','ready','running','waiting','passed','failed')",
            name="ck_demo_step_status",
        ),
        CheckConstraint("required_role IN ('operator','reviewer')", name="ck_demo_step_role"),
        Index("ix_demo_steps_run_status", "run_id", "status", "number"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(40), nullable=False)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    key: Mapped[str] = mapped_column(String(20), nullable=False)
    title: Mapped[str] = mapped_column(String(100), nullable=False)
    why: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="locked")
    required_role: Mapped[str] = mapped_column(String(20), nullable=False, default="operator")
    phase: Mapped[str] = mapped_column(String(20), nullable=False, default="main")
    checks: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    events: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    evidence: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    failure_sentence: Mapped[str | None] = mapped_column(Text)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(40))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LoginAttempt(Base):
    __tablename__ = "login_attempts"
    __table_args__ = (
        UniqueConstraint("account_key", "client_key", name="uq_login_attempt_bucket"),
        Index("ix_login_attempts_prune", "window_started_at"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    account_key: Mapped[str] = mapped_column(String(64), nullable=False)
    client_key: Mapped[str] = mapped_column(String(64), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    window_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Refund(Base):
    __tablename__ = "refunds"
    __table_args__ = (
        ForeignKeyConstraint(
            ["payment_id", "merchant_id", "organisation_id", "currency"],
            [
                "payments.id",
                "payments.merchant_id",
                "payments.organisation_id",
                "payments.currency",
            ],
            name="fk_refunds_payment_scope_currency",
        ),
        ForeignKeyConstraint(
            ["requested_by_user_id"], ["users.id"], name="fk_refunds_requested_by_user_id_users"
        ),
        ForeignKeyConstraint(
            ["requested_by_key_id"], ["api_keys.id"], name="fk_refunds_requested_by_key_id_api_keys"
        ),
        UniqueConstraint(
            "id", "merchant_id", "organisation_id", "currency", name="uq_refunds_scope_currency"
        ),
        CheckConstraint("amount_minor BETWEEN 1 AND 10000000000", name="ck_refund_amount"),
        CheckConstraint(
            "status IN ('accepted','processing','unknown','succeeded','failed')",
            name="ck_refund_status",
        ),
        CheckConstraint("currency = 'GBP'", name="ck_refund_currency_gbp"),
        Index("ix_refunds_merchant_created_id", "merchant_id", "created_at", "id"),
        Index("ix_refunds_payment_status", "payment_id", "status"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    payment_id: Mapped[str] = mapped_column(String(40), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="accepted")
    requested_by_user_id: Mapped[str | None] = mapped_column(String(40))
    requested_by_key_id: Mapped[str | None] = mapped_column(String(40))
    failure_code: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Payout(Base):
    __tablename__ = "payouts"
    __table_args__ = (
        CheckConstraint(
            "status IN ('awaiting_approval','accepted','processing','unknown','succeeded','failed','rejected','expired')",  # noqa: E501
            name="ck_payout_status",
        ),
        CheckConstraint("amount_minor BETWEEN 1 AND 10000000000", name="ck_payout_amount"),
        CheckConstraint(
            "approved_by_user_id IS NULL OR approved_by_user_id IS DISTINCT FROM requested_by_user_id",  # noqa: E501
            name="ck_payout_checker_distinct",
        ),
        CheckConstraint(
            "status IN ('awaiting_approval','rejected','expired') OR "
            "(approved_by_user_id IS NOT NULL AND requested_by_user_id IS NOT NULL)",
            name="ck_payout_two_people",
        ),
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_payouts_merchant_scope",
        ),
        ForeignKeyConstraint(
            ["requested_by_user_id"], ["users.id"], name="fk_payouts_requested_by_user_id_users"
        ),
        ForeignKeyConstraint(
            ["requested_by_key_id"], ["api_keys.id"], name="fk_payouts_requested_by_key_id_api_keys"
        ),
        ForeignKeyConstraint(
            ["approved_by_user_id"], ["users.id"], name="fk_payouts_approved_by_user_id_users"
        ),
        ForeignKeyConstraint(
            ["decided_by_user_id"], ["users.id"], name="fk_payouts_decided_by_user_id_users"
        ),
        UniqueConstraint(
            "id", "merchant_id", "organisation_id", "currency", name="uq_payouts_scope_currency"
        ),
        CheckConstraint("currency = 'GBP'", name="ck_payout_currency_gbp"),
        Index("ix_payouts_merchant_created_id", "merchant_id", "created_at", "id"),
        Index("ix_payouts_due", "status", "expires_at", "id"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="awaiting_approval")
    requested_by_user_id: Mapped[str | None] = mapped_column(String(40))
    requested_by_key_id: Mapped[str | None] = mapped_column(String(40))
    approved_by_user_id: Mapped[str | None] = mapped_column(String(40))
    decided_by_user_id: Mapped[str | None] = mapped_column(String(40))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_code: Mapped[str | None] = mapped_column(String(80))
    reason: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Reservation(Base):
    __tablename__ = "reservations"
    __table_args__ = (
        CheckConstraint("status IN ('active','consumed','released')", name="ck_reservation_status"),
        CheckConstraint("amount_minor > 0", name="ck_reservation_amount"),
        CheckConstraint(
            "(refund_id IS NULL) <> (payout_id IS NULL)", name="ck_reservation_one_owner"
        ),
        ForeignKeyConstraint(
            ["refund_id", "merchant_id", "organisation_id", "currency"],
            ["refunds.id", "refunds.merchant_id", "refunds.organisation_id", "refunds.currency"],
            name="fk_reservations_refund_scope_currency",
        ),
        ForeignKeyConstraint(
            ["payout_id", "merchant_id", "organisation_id", "currency"],
            ["payouts.id", "payouts.merchant_id", "payouts.organisation_id", "payouts.currency"],
            name="fk_reservations_payout_scope_currency",
        ),
        ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], name="fk_reservations_created_by_user_id_users"
        ),
        ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
        ),
        Index(
            "uq_reservation_refund_once",
            "refund_id",
            unique=True,
            postgresql_where=text("refund_id IS NOT NULL"),
        ),
        Index(
            "uq_reservation_payout_once",
            "payout_id",
            unique=True,
            postgresql_where=text("payout_id IS NOT NULL"),
        ),
        CheckConstraint("currency = 'GBP'", name="ck_reservations_currency_gbp"),
        Index("ix_reservations_merchant_status", "merchant_id", "status", "id"),
        Index("ix_reservations_refund_status", "refund_id", "status"),
        Index("ix_reservations_payout_status", "payout_id", "status"),
    )
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(40), nullable=False)
    refund_id: Mapped[str | None] = mapped_column(String(40))
    payout_id: Mapped[str | None] = mapped_column(String(40))
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="GBP")
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_by_user_id: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
