"""Create independent processor records and least-privilege runtime grants."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_processor_records"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table("provider_balances", sa.Column("merchant_id", sa.String(64), primary_key=True))
    op.create_table(
        "operations",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("reference", sa.String(64), nullable=False, unique=True),
        sa.Column("merchant_id", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("payment_method", sa.String(32)),
        sa.Column("original_reference", sa.String(64)),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("failure_code", sa.String(40)),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "recorded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("amount_minor > 0", name="ck_operation_positive_amount"),
        sa.CheckConstraint("kind IN ('capture','refund','payout')", name="ck_operation_kind"),
        sa.CheckConstraint("status IN ('succeeded','failed')", name="ck_operation_status"),
        sa.CheckConstraint("currency = 'GBP'", name="ck_operation_currency"),
    )
    op.create_index("ix_operations_merchant_id", "operations", ["merchant_id"])
    op.create_table(
        "operation_attempts",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("reference", sa.String(64), nullable=False),
        sa.Column("operation_id", sa.String(40), sa.ForeignKey("operations.id")),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column(
            "received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("result", sa.String(32), nullable=False),
        sa.CheckConstraint("kind IN ('capture','refund','payout')", name="ck_attempt_kind"),
    )
    op.create_index("ix_operation_attempts_reference", "operation_attempts", ["reference"])
    op.create_table(
        "callback_events",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("operation_id", sa.String(40), sa.ForeignKey("operations.id"), nullable=False),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("state", sa.String(12), nullable=False),
        sa.Column("copies", sa.Integer(), nullable=False),
        sa.Column("amount_delta_minor", sa.BigInteger(), nullable=False),
        sa.Column("bad_signature_first", sa.Boolean(), nullable=False),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("lease_token", sa.String(40)),
        sa.Column("max_attempts", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "state IN ('queued','held','lost','delivered','failed','rejected')",
            name="ck_callback_state",
        ),
    )
    op.create_table(
        "callback_deliveries",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("event_id", sa.String(40), sa.ForeignKey("callback_events.id"), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("status_code", sa.Integer()),
        sa.Column("error", sa.Text()),
        sa.UniqueConstraint("event_id", "attempt_no"),
    )
    op.create_index("ix_callback_deliveries_event_id", "callback_deliveries", ["event_id"])
    op.create_table(
        "statement_revisions",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("statement_id", sa.String(40), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("merchant_id", sa.String(64), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("opening_balance_minor", sa.BigInteger(), nullable=False),
        sa.Column("closing_balance_minor", sa.BigInteger(), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.UniqueConstraint("statement_id", "revision"),
        sa.CheckConstraint("currency = 'GBP'", name="ck_statement_revision_currency"),
        sa.CheckConstraint('"end" > start', name="ck_statement_revision_interval"),
    )
    op.create_index("ix_statement_revisions_statement_id", "statement_revisions", ["statement_id"])
    op.create_table(
        "statement_lines",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column(
            "revision_id", sa.String(40), sa.ForeignKey("statement_revisions.id"), nullable=False
        ),
        sa.Column("line_id", sa.String(24), nullable=False),
        sa.Column("operation_reference", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("revision_id", "line_id"),
        sa.CheckConstraint("kind IN ('capture','refund','payout')", name="ck_statement_line_kind"),
        sa.CheckConstraint("currency = 'GBP'", name="ck_statement_line_currency"),
    )
    op.create_index("ix_statement_lines_revision_id", "statement_lines", ["revision_id"])
    op.create_table(
        "faults",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("merchant_id", sa.String(64), nullable=False),
        sa.Column("fault", sa.String(40), nullable=False),
        sa.Column("count_remaining", sa.Integer(), nullable=False),
        sa.Column("params", postgresql.JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index("ix_faults_merchant_id", "faults", ["merchant_id"])
    op.execute("""
      CREATE FUNCTION processor_immutable_statement() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN RAISE EXCEPTION 'statement records are immutable'; END $$;
      CREATE TRIGGER statement_revision_immutable BEFORE UPDATE OR DELETE ON statement_revisions
        FOR EACH ROW EXECUTE FUNCTION processor_immutable_statement();
      CREATE TRIGGER statement_line_immutable BEFORE UPDATE OR DELETE ON statement_lines
        FOR EACH ROW EXECUTE FUNCTION processor_immutable_statement();
      CREATE TRIGGER statement_revision_no_truncate BEFORE TRUNCATE ON statement_revisions
        FOR EACH STATEMENT EXECUTE FUNCTION processor_immutable_statement();
      CREATE TRIGGER statement_line_no_truncate BEFORE TRUNCATE ON statement_lines
        FOR EACH STATEMENT EXECUTE FUNCTION processor_immutable_statement();
      REVOKE UPDATE, DELETE, TRUNCATE ON operations, operation_attempts, callback_deliveries
        FROM processor_app;
      GRANT SELECT, INSERT ON operations, operation_attempts, callback_deliveries TO processor_app;
      GRANT SELECT, INSERT, UPDATE, DELETE ON callback_events, faults, provider_balances
        TO processor_app;
      GRANT SELECT, INSERT ON statement_revisions, statement_lines TO processor_app;
      REVOKE TRUNCATE ON statement_revisions, statement_lines FROM processor_app;
      GRANT USAGE ON SCHEMA public TO processor_app;
    """)


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS processor_immutable_statement() CASCADE")
    for table in (
        "faults",
        "statement_lines",
        "statement_revisions",
        "callback_deliveries",
        "callback_events",
        "operation_attempts",
        "operations",
        "provider_balances",
    ):
        op.drop_table(table)
