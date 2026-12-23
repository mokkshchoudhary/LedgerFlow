"""Reliable delivery, provider facts and bounded recovery work.

Revision ID: 0002_reliable_delivery
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002_reliable_delivery"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("operations", sa.Column("provider_operation_id", sa.String(80)))
    op.add_column("operations", sa.Column("provider_effective_at", sa.DateTime(timezone=True)))
    op.add_column("operations", sa.Column("provider_occurred_at", sa.DateTime(timezone=True)))
    op.add_column(
        "operations",
        sa.Column("recheck_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column("operations", sa.Column("next_check_at", sa.DateTime(timezone=True)))
    op.add_column("operations", sa.Column("recheck_lease_until", sa.DateTime(timezone=True)))
    op.add_column(
        "operations",
        sa.Column("needs_attention", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "operations",
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_check_constraint(
        "ck_operations_recheck_attempts_nonnegative", "operations", "recheck_attempts >= 0"
    )
    op.create_index(
        "ix_operations_recheck_due", "operations", ["next_check_at", "recheck_lease_until"]
    )

    op.add_column("outbox_events", sa.Column("lease_until", sa.DateTime(timezone=True)))
    op.add_column("outbox_events", sa.Column("lease_token", sa.String(40)))
    op.add_column("outbox_events", sa.Column("published_at", sa.DateTime(timezone=True)))
    op.add_column(
        "outbox_events",
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column("outbox_events", sa.Column("last_error", sa.String(120)))
    op.add_column("outbox_events", sa.Column("next_attempt_at", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "ck_outbox_attempts_nonnegative", "outbox_events", "attempt_count >= 0"
    )
    op.create_index(
        "ix_outbox_unpublished_due",
        "outbox_events",
        ["next_attempt_at", "created_at"],
        postgresql_where=sa.text("published_at IS NULL"),
    )

    op.create_table(
        "inbox_events",
        sa.Column("id", sa.String(40), nullable=False),
        sa.Column("consumer", sa.String(80), nullable=False),
        sa.Column("event_id", sa.String(40), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_inbox_events"),
        sa.UniqueConstraint("consumer", "event_id", name="uq_inbox_consumer_event"),
        sa.CheckConstraint("state IN ('started','complete')", name="ck_inbox_events_state"),
        sa.CheckConstraint("attempt_count >= 0", name="ck_inbox_events_attempt_count"),
    )
    op.create_index("ix_inbox_events_lease", "inbox_events", ["state", "lease_until"])

    op.create_table(
        "delivery_attempts",
        sa.Column("id", sa.String(40), nullable=False),
        sa.Column("operation_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("organisation_id", sa.String(40), nullable=False),
        sa.Column("channel", sa.String(24), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("http_status", sa.Integer()),
        sa.Column("details", sa.JSON(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_delivery_attempts"),
        sa.ForeignKeyConstraint(
            ["operation_id", "merchant_id", "organisation_id"],
            ["operations.id", "operations.merchant_id", "operations.organisation_id"],
            name="fk_delivery_attempts_operation_scope",
        ),
        sa.UniqueConstraint(
            "operation_id", "channel", "attempt_no", name="uq_delivery_attempt_operation_channel_no"
        ),
        sa.CheckConstraint("attempt_no > 0", name="ck_delivery_attempts_number_positive"),
        sa.CheckConstraint(
            "outcome IN ('started','http_response','http_error','network_error','invalid_response',"
            "'rejected','identity_mismatch','accepted','applied','duplicate','stale','investigation')",
            name="ck_delivery_attempts_outcome",
        ),
    )
    op.create_index(
        "ix_delivery_attempts_operation",
        "delivery_attempts",
        ["operation_id", "channel", "attempt_no"],
    )

    op.create_table(
        "callback_receipts",
        sa.Column("id", sa.String(40), nullable=False),
        sa.Column("event_id", sa.String(80), nullable=False),
        sa.Column("delivery_id", sa.String(80), nullable=False),
        sa.Column("operation_id", sa.String(40)),
        sa.Column("merchant_id", sa.String(40)),
        sa.Column("organisation_id", sa.String(40)),
        sa.Column("result", sa.String(40), nullable=False),
        sa.Column("metadata", sa.JSON(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_callback_receipts"),
        sa.ForeignKeyConstraint(
            ["operation_id", "merchant_id", "organisation_id"],
            ["operations.id", "operations.merchant_id", "operations.organisation_id"],
            name="fk_callback_receipts_operation_scope",
        ),
        sa.UniqueConstraint("delivery_id", name="uq_callback_delivery"),
        sa.CheckConstraint(
            "(operation_id IS NULL AND merchant_id IS NULL AND organisation_id IS NULL) OR "
            "(operation_id IS NOT NULL AND merchant_id IS NOT NULL "
            "AND organisation_id IS NOT NULL)",
            name="ck_callback_receipts_owner_scope",
        ),
        sa.CheckConstraint(
            "result IN ('accepted','applied','duplicate','stale','investigation',"
            "'identity_mismatch','rejected')",
            name="ck_callback_receipts_result",
        ),
    )
    op.create_index(
        "ix_callback_receipts_operation", "callback_receipts", ["operation_id", "created_at"]
    )
    op.create_index("ix_callback_receipts_event", "callback_receipts", ["event_id"])

    op.create_table(
        "dead_letters",
        sa.Column("id", sa.String(40), nullable=False),
        sa.Column("event_id", sa.String(40), nullable=False),
        sa.Column("operation_id", sa.String(40)),
        sa.Column("merchant_id", sa.String(40)),
        sa.Column("organisation_id", sa.String(40)),
        sa.Column("reason", sa.String(80), nullable=False),
        sa.Column("envelope", sa.JSON(), nullable=False),
        sa.Column("redriven_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_dead_letters"),
        sa.ForeignKeyConstraint(
            ["operation_id", "merchant_id", "organisation_id"],
            ["operations.id", "operations.merchant_id", "operations.organisation_id"],
            name="fk_dead_letters_operation_scope",
        ),
        sa.UniqueConstraint("event_id", "reason", name="uq_dead_letters_event_reason"),
        sa.CheckConstraint(
            "(operation_id IS NULL AND merchant_id IS NULL AND organisation_id IS NULL) OR "
            "(operation_id IS NOT NULL AND merchant_id IS NOT NULL "
            "AND organisation_id IS NOT NULL)",
            name="ck_dead_letters_owner_scope",
        ),
        sa.CheckConstraint(
            "redriven_at IS NULL OR redriven_at >= created_at", name="ck_dead_letters_redrive_time"
        ),
    )
    op.create_index("ix_dead_letters_operation", "dead_letters", ["operation_id", "created_at"])
    op.create_index("ix_dead_letters_due_redrive", "dead_letters", ["redriven_at", "created_at"])

    op.create_table(
        "investigations",
        sa.Column("id", sa.String(40), nullable=False),
        sa.Column("operation_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("organisation_id", sa.String(40), nullable=False),
        sa.Column("reason", sa.String(80), nullable=False),
        sa.Column("facts", sa.JSON(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_investigations"),
        sa.ForeignKeyConstraint(
            ["operation_id", "merchant_id", "organisation_id"],
            ["operations.id", "operations.merchant_id", "operations.organisation_id"],
            name="fk_investigations_operation_scope",
        ),
        sa.UniqueConstraint("operation_id", "reason", name="uq_investigations_operation_reason"),
    )
    op.create_index("ix_investigations_operation", "investigations", ["operation_id", "created_at"])

    op.execute(
        "GRANT SELECT, UPDATE (status, provider_operation_id, provider_effective_at, "
        "provider_occurred_at, recheck_attempts, next_check_at, recheck_lease_until, "
        "needs_attention, updated_at) ON public.operations TO ledgerflow_app"
    )
    op.execute("GRANT SELECT, UPDATE (status) ON public.payments TO ledgerflow_app")
    op.execute(
        "GRANT SELECT, UPDATE (lease_until, lease_token, published_at, attempt_count, "
        "last_error, next_attempt_at) ON public.outbox_events TO ledgerflow_app"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON public.inbox_events TO ledgerflow_app")
    op.execute("GRANT SELECT, INSERT, UPDATE ON public.delivery_attempts TO ledgerflow_app")
    op.execute(
        "GRANT SELECT, INSERT ON public.callback_receipts, public.investigations TO ledgerflow_app"
    )
    op.execute("GRANT SELECT, INSERT ON public.dead_letters TO ledgerflow_app")
    op.execute("GRANT UPDATE (redriven_at) ON public.dead_letters TO ledgerflow_app")


def downgrade() -> None:
    op.drop_index("ix_investigations_operation", table_name="investigations")
    op.drop_table("investigations")
    op.drop_index("ix_dead_letters_due_redrive", table_name="dead_letters")
    op.drop_index("ix_dead_letters_operation", table_name="dead_letters")
    op.drop_table("dead_letters")
    op.drop_index("ix_callback_receipts_event", table_name="callback_receipts")
    op.drop_index("ix_callback_receipts_operation", table_name="callback_receipts")
    op.drop_table("callback_receipts")
    op.drop_index("ix_delivery_attempts_operation", table_name="delivery_attempts")
    op.drop_table("delivery_attempts")
    op.drop_index("ix_inbox_events_lease", table_name="inbox_events")
    op.drop_table("inbox_events")
    for constraint in ("ck_outbox_attempts_nonnegative",):
        op.drop_constraint(constraint, "outbox_events", type_="check")
    op.drop_index("ix_outbox_unpublished_due", table_name="outbox_events")
    for column in (
        "next_attempt_at",
        "last_error",
        "attempt_count",
        "published_at",
        "lease_token",
        "lease_until",
    ):
        op.drop_column("outbox_events", column)
    op.drop_index("ix_operations_recheck_due", table_name="operations")
    op.drop_constraint("ck_operations_recheck_attempts_nonnegative", "operations", type_="check")
    for column in (
        "updated_at",
        "needs_attention",
        "recheck_lease_until",
        "next_check_at",
        "recheck_attempts",
        "provider_occurred_at",
        "provider_effective_at",
        "provider_operation_id",
    ):
        op.drop_column("operations", column)
