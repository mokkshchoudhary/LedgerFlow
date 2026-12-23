"""Immutable statement versions and durable reconciliation jobs."""

# ruff: noqa: E501

import sqlalchemy as sa
from alembic import op

revision = "0004_statement_reconciliation"
down_revision = "0003_refunds_payouts_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "statement_versions",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("organisation_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("statement_identifier", sa.String(160), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="imported"),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("opening_balance_minor", sa.BigInteger(), nullable=False),
        sa.Column("closing_balance_minor", sa.BigInteger(), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.Column("line_count", sa.Integer(), nullable=False),
        sa.Column("imported_by_type", sa.String(20), nullable=False),
        sa.Column("imported_by_id", sa.String(40), nullable=False),
        sa.Column("imported_by_user_id", sa.String(40)),
        sa.Column("superseded_by", sa.String(40)),
        sa.Column("latest_run_id", sa.String(40)),
        sa.Column("errors", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_statement_version_merchant_tenant",
        ),
        sa.ForeignKeyConstraint(
            ["imported_by_user_id"], ["users.id"], name="fk_statement_version_import_user"
        ),
        sa.UniqueConstraint(
            "merchant_id", "statement_identifier", "revision", name="uq_statement_revision"
        ),
        sa.UniqueConstraint(
            "merchant_id",
            "currency",
            "period_start",
            "period_end",
            "checksum",
            "opening_balance_minor",
            name="uq_statement_coverage_checksum",
        ),
        sa.UniqueConstraint("id", "merchant_id", name="uq_statement_scope"),
        sa.CheckConstraint("revision > 0", name="ck_statement_revision_positive"),
        sa.CheckConstraint(
            "status IN ('pending','imported','rejected')", name="ck_statement_status"
        ),
        sa.CheckConstraint(
            "imported_by_type IN ('user','api_key','system')", name="ck_statement_actor_type"
        ),
        sa.CheckConstraint("currency = 'GBP'", name="ck_statement_currency_gbp"),
        sa.CheckConstraint("period_start < period_end", name="ck_statement_period"),
        sa.CheckConstraint("source IN ('simulator','csv')", name="ck_statement_source"),
    )
    op.create_index(
        "ix_statement_versions_merchant_created",
        "statement_versions",
        ["merchant_id", "created_at", "id"],
    )
    op.create_index(
        "ix_statement_versions_latest",
        "statement_versions",
        ["merchant_id", "statement_identifier", "revision"],
    )

    op.create_table(
        "statement_lines",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("statement_version_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("row_number", sa.Integer(), nullable=False),
        sa.Column("line_id", sa.String(120), nullable=False),
        sa.Column("operation_reference", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["statement_version_id", "merchant_id"],
            ["statement_versions.id", "statement_versions.merchant_id"],
            name="fk_statement_line_statement_scope",
        ),
        sa.UniqueConstraint("id", "merchant_id", name="uq_statement_line_scope"),
        sa.UniqueConstraint("statement_version_id", "row_number", name="uq_statement_line_row"),
        sa.UniqueConstraint("statement_version_id", "line_id", name="uq_statement_line_id"),
        sa.CheckConstraint("row_number >= 2", name="ck_statement_line_row_number"),
        sa.CheckConstraint("kind IN ('capture','refund','payout')", name="ck_statement_line_kind"),
        sa.CheckConstraint(
            "amount_minor BETWEEN -10000000000 AND 10000000000 AND amount_minor <> 0",
            name="ck_statement_line_amount_range",
        ),
        sa.CheckConstraint("currency = 'GBP'", name="ck_statement_line_currency_gbp"),
    )
    op.create_index(
        "ix_statement_lines_reference",
        "statement_lines",
        ["statement_version_id", "operation_reference"],
    )

    op.create_table(
        "reconciliation_runs",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("organisation_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("statement_version_id", sa.String(40), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("created_by_type", sa.String(20), nullable=False),
        sa.Column("created_by_id", sa.String(40), nullable=False),
        sa.Column("cutoff_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("grace_seconds", sa.Integer(), nullable=False, server_default="300"),
        sa.Column("input_fingerprint", sa.String(64)),
        sa.Column("grace_pending_allowed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("counts", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("provider_closing_minor", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("application_closing_minor", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("difference_minor", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("unmatched_provider_minor", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column(
            "unmatched_application_minor", sa.BigInteger(), nullable=False, server_default="0"
        ),
        sa.Column("open_material_exceptions", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_recheck_at", sa.DateTime(timezone=True)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["statement_version_id", "merchant_id"],
            ["statement_versions.id", "statement_versions.merchant_id"],
            name="fk_reconciliation_run_statement_scope",
        ),
        sa.ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_reconciliation_run_merchant_tenant",
        ),
        sa.UniqueConstraint("id", "merchant_id", name="uq_reconciliation_run_scope"),
        sa.UniqueConstraint(
            "id", "merchant_id", "organisation_id", name="uq_reconciliation_run_tenant_scope"
        ),
        sa.CheckConstraint(
            "status IN ('queued','running','clean','pending','exceptions','failed')",
            name="ck_reconciliation_run_status",
        ),
        sa.CheckConstraint("grace_seconds BETWEEN 0 AND 86400", name="ck_reconciliation_grace"),
    )
    op.create_index(
        "ix_reconciliation_runs_due", "reconciliation_runs", ["status", "next_recheck_at", "id"]
    )
    op.create_index(
        "ix_reconciliation_runs_merchant_created",
        "reconciliation_runs",
        ["merchant_id", "created_at", "id"],
    )

    op.create_table(
        "reconciliation_matches",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("run_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("match_key", sa.String(240), nullable=False),
        sa.Column("operation_reference", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("provider_amount_minor", sa.BigInteger()),
        sa.Column("application_amount_minor", sa.BigInteger()),
        sa.Column("difference_minor", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("statement_line_id", sa.String(40)),
        sa.Column("line_id", sa.String(120)),
        sa.Column("journal_id", sa.String(40)),
        sa.Column("material", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("exception_id", sa.String(40)),
        sa.ForeignKeyConstraint(
            ["run_id", "merchant_id"],
            ["reconciliation_runs.id", "reconciliation_runs.merchant_id"],
            name="fk_reconciliation_match_run_scope",
        ),
        sa.ForeignKeyConstraint(
            ["statement_line_id", "merchant_id"],
            ["statement_lines.id", "statement_lines.merchant_id"],
            name="fk_reconciliation_match_line_scope",
        ),
        sa.ForeignKeyConstraint(
            ["journal_id", "merchant_id", "currency"],
            ["journals.id", "journals.merchant_id", "journals.currency"],
            name="fk_reconciliation_match_journal_scope",
        ),
        sa.UniqueConstraint("run_id", "match_key", name="uq_reconciliation_match_key"),
        sa.UniqueConstraint("id", "merchant_id", name="uq_reconciliation_match_scope"),
        sa.CheckConstraint(
            "reason IN ('exact','amount_mismatch','missing_at_provider','missing_locally','duplicate','timing_pending','conflicting_identity')",
            name="ck_reconciliation_match_reason",
        ),
    )
    op.create_index(
        "ix_reconciliation_matches_run_reason", "reconciliation_matches", ["run_id", "reason", "id"]
    )

    op.create_table(
        "reconciliation_exceptions",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("organisation_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("run_id", sa.String(40), nullable=False),
        sa.Column("statement_version_id", sa.String(40), nullable=False),
        sa.Column("match_id", sa.String(40)),
        sa.Column("last_seen_run_id", sa.String(40), nullable=False),
        sa.Column("operation_reference", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("material", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("provider_amount_minor", sa.BigInteger()),
        sa.Column("application_amount_minor", sa.BigInteger()),
        sa.Column("difference_minor", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="open"),
        sa.Column("assigned_to_user_id", sa.String(40)),
        sa.Column("resolved_by_user_id", sa.String(40)),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("resolution_reason", sa.Text()),
        sa.Column("evidence_run_id", sa.String(40)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["run_id", "merchant_id", "organisation_id"],
            [
                "reconciliation_runs.id",
                "reconciliation_runs.merchant_id",
                "reconciliation_runs.organisation_id",
            ],
            name="fk_reconciliation_exception_run_scope",
        ),
        sa.ForeignKeyConstraint(
            ["statement_version_id", "merchant_id"],
            ["statement_versions.id", "statement_versions.merchant_id"],
            name="fk_reconciliation_exception_statement_scope",
        ),
        sa.ForeignKeyConstraint(
            ["match_id", "merchant_id"],
            ["reconciliation_matches.id", "reconciliation_matches.merchant_id"],
            name="fk_reconciliation_exception_match_scope",
        ),
        sa.ForeignKeyConstraint(
            ["last_seen_run_id", "merchant_id"],
            ["reconciliation_runs.id", "reconciliation_runs.merchant_id"],
            name="fk_reconciliation_exception_last_run_scope",
        ),
        sa.ForeignKeyConstraint(
            ["evidence_run_id", "merchant_id"],
            ["reconciliation_runs.id", "reconciliation_runs.merchant_id"],
            name="fk_reconciliation_exception_evidence_run_scope",
        ),
        sa.ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_reconciliation_exception_merchant_tenant",
        ),
        sa.ForeignKeyConstraint(
            ["assigned_to_user_id"], ["users.id"], name="fk_reconciliation_exception_assignee"
        ),
        sa.ForeignKeyConstraint(
            ["resolved_by_user_id"], ["users.id"], name="fk_reconciliation_exception_resolver"
        ),
        sa.UniqueConstraint("id", "merchant_id", name="uq_reconciliation_exception_scope"),
        sa.CheckConstraint(
            "status IN ('open','investigating','resolved')",
            name="ck_reconciliation_exception_status",
        ),
    )
    op.create_index(
        "ix_reconciliation_exceptions_hold",
        "reconciliation_exceptions",
        ["merchant_id", "material", "status"],
    )
    op.create_index(
        "ix_reconciliation_exceptions_merchant_created",
        "reconciliation_exceptions",
        ["merchant_id", "created_at", "id"],
    )
    op.create_index(
        "uq_reconciliation_exception_open_reference_kind",
        "reconciliation_exceptions",
        ["merchant_id", "operation_reference", "kind"],
        unique=True,
        postgresql_where=sa.text("status IN ('open','investigating')"),
    )

    op.create_table(
        "reconciliation_exception_history",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("exception_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("run_id", sa.String(40)),
        sa.Column("actor_type", sa.String(20), nullable=False),
        sa.Column("actor_id", sa.String(40), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("note", sa.Text()),
        sa.Column("evidence_run_id", sa.String(40)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["exception_id", "merchant_id"],
            ["reconciliation_exceptions.id", "reconciliation_exceptions.merchant_id"],
            name="fk_reconciliation_history_exception_scope",
        ),
        sa.ForeignKeyConstraint(
            ["run_id", "merchant_id"],
            ["reconciliation_runs.id", "reconciliation_runs.merchant_id"],
            name="fk_reconciliation_history_run_scope",
        ),
        sa.ForeignKeyConstraint(
            ["evidence_run_id", "merchant_id"],
            ["reconciliation_runs.id", "reconciliation_runs.merchant_id"],
            name="fk_reconciliation_history_evidence_run_scope",
        ),
    )

    op.create_table(
        "statement_imports",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("organisation_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("requested_revision", sa.Integer()),
        sa.Column("statement_identifier", sa.String(160)),
        sa.Column("currency", sa.String(3)),
        sa.Column("opening_balance_minor", sa.BigInteger()),
        sa.Column("closing_balance_minor", sa.BigInteger()),
        sa.Column("csv_text", sa.Text()),
        sa.Column("actor_type", sa.String(20), nullable=False),
        sa.Column("actor_id", sa.String(40), nullable=False),
        sa.Column("imported_by_user_id", sa.String(40)),
        sa.Column("correlation_id", sa.String(40), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("existing", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("statement_id", sa.String(40)),
        sa.Column("errors", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_statement_import_merchant_tenant",
        ),
        sa.ForeignKeyConstraint(
            ["statement_id", "merchant_id"],
            ["statement_versions.id", "statement_versions.merchant_id"],
            name="fk_statement_import_statement_scope",
        ),
        sa.ForeignKeyConstraint(
            ["imported_by_user_id"], ["users.id"], name="fk_statement_import_user"
        ),
        sa.CheckConstraint("source IN ('csv','simulator')", name="ck_statement_import_source"),
        sa.CheckConstraint(
            "status IN ('queued','running','imported','rejected','failed')",
            name="ck_statement_import_status",
        ),
        sa.CheckConstraint("period_start < period_end", name="ck_statement_import_period"),
    )
    op.create_index(
        "ix_statement_imports_due",
        "statement_imports",
        ["status", "lease_until", "created_at", "id"],
    )
    op.create_index(
        "ix_statement_imports_merchant_created",
        "statement_imports",
        ["merchant_id", "created_at", "id"],
    )

    op.create_foreign_key(
        "fk_reconciliation_match_exception_scope",
        "reconciliation_matches",
        "reconciliation_exceptions",
        ["exception_id", "merchant_id"],
        ["id", "merchant_id"],
        deferrable=True,
        initially="DEFERRED",
    )
    op.create_foreign_key(
        "fk_statement_superseded_scope",
        "statement_versions",
        "statement_versions",
        ["superseded_by", "merchant_id"],
        ["id", "merchant_id"],
    )
    op.create_foreign_key(
        "fk_statement_latest_run_scope",
        "statement_versions",
        "reconciliation_runs",
        ["latest_run_id", "merchant_id"],
        ["id", "merchant_id"],
    )

    op.execute("""
        CREATE FUNCTION ledgerflow_statement_version_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'statement versions are immutable';
          END IF;
          IF NEW.id IS DISTINCT FROM OLD.id
             OR NEW.organisation_id IS DISTINCT FROM OLD.organisation_id
             OR NEW.merchant_id IS DISTINCT FROM OLD.merchant_id
             OR NEW.statement_identifier IS DISTINCT FROM OLD.statement_identifier
             OR NEW.revision IS DISTINCT FROM OLD.revision
             OR (NEW.status IS DISTINCT FROM OLD.status
                 AND NOT (OLD.status = 'pending' AND NEW.status = 'imported'))
             OR NEW.source IS DISTINCT FROM OLD.source
             OR NEW.currency IS DISTINCT FROM OLD.currency
             OR NEW.opening_balance_minor IS DISTINCT FROM OLD.opening_balance_minor
             OR NEW.closing_balance_minor IS DISTINCT FROM OLD.closing_balance_minor
             OR NEW.period_start IS DISTINCT FROM OLD.period_start
             OR NEW.period_end IS DISTINCT FROM OLD.period_end
             OR NEW.checksum IS DISTINCT FROM OLD.checksum
             OR NEW.line_count IS DISTINCT FROM OLD.line_count
             OR NEW.imported_by_type IS DISTINCT FROM OLD.imported_by_type
             OR NEW.imported_by_id IS DISTINCT FROM OLD.imported_by_id
             OR NEW.imported_by_user_id IS DISTINCT FROM OLD.imported_by_user_id
             OR NEW.errors::text IS DISTINCT FROM OLD.errors::text
             OR NEW.created_at IS DISTINCT FROM OLD.created_at
             OR (OLD.superseded_by IS NOT NULL AND NEW.superseded_by IS DISTINCT FROM OLD.superseded_by)
             THEN
            RAISE EXCEPTION 'statement version content is immutable';
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute(
        "CREATE TRIGGER trg_statement_version_guard BEFORE UPDATE OR DELETE ON statement_versions FOR EACH ROW EXECUTE FUNCTION ledgerflow_statement_version_guard()"
    )
    op.execute("""
        CREATE FUNCTION ledgerflow_statement_line_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE parent_status TEXT;
        BEGIN
          IF TG_OP = 'INSERT' THEN
            SELECT status INTO parent_status
              FROM statement_versions WHERE id = NEW.statement_version_id FOR KEY SHARE;
            IF parent_status IS DISTINCT FROM 'pending' THEN
              RAISE EXCEPTION 'statement source rows cannot be added after import';
            END IF;
            RETURN NEW;
          END IF;
          RAISE EXCEPTION 'statement source rows are immutable';
        END $$
    """)
    op.execute(
        "CREATE TRIGGER trg_statement_line_guard BEFORE INSERT OR UPDATE OR DELETE "
        "ON statement_lines FOR EACH ROW EXECUTE FUNCTION ledgerflow_statement_line_guard()"
    )

    op.execute("""
        CREATE FUNCTION ledgerflow_reconciliation_run_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'DELETE' THEN
            RAISE EXCEPTION 'reconciliation runs are immutable';
          END IF;
          IF OLD.status IN ('clean','pending','exceptions','failed')
             AND (to_jsonb(NEW) - 'open_material_exceptions')
                 IS DISTINCT FROM (to_jsonb(OLD) - 'open_material_exceptions') THEN
            RAISE EXCEPTION 'finished reconciliation runs are immutable';
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute(
        "CREATE TRIGGER trg_reconciliation_run_guard BEFORE UPDATE OR DELETE "
        "ON reconciliation_runs FOR EACH ROW EXECUTE FUNCTION ledgerflow_reconciliation_run_guard()"
    )
    op.execute("""
        CREATE FUNCTION ledgerflow_reconciliation_match_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE parent_status TEXT;
        BEGIN
          IF TG_OP = 'INSERT' THEN
            SELECT status INTO parent_status FROM reconciliation_runs WHERE id = NEW.run_id FOR KEY SHARE;
            IF parent_status NOT IN ('queued','running') THEN
              RAISE EXCEPTION 'matches cannot be added to a finished run';
            END IF;
            RETURN NEW;
          END IF;
          RAISE EXCEPTION 'reconciliation matches are immutable';
        END $$
    """)
    op.execute(
        "CREATE TRIGGER trg_reconciliation_match_guard BEFORE INSERT OR UPDATE OR DELETE "
        "ON reconciliation_matches FOR EACH ROW EXECUTE FUNCTION ledgerflow_reconciliation_match_guard()"
    )

    op.execute("GRANT SELECT, INSERT ON statement_versions, statement_lines TO ledgerflow_app")
    op.execute(
        "GRANT UPDATE (status, superseded_by, latest_run_id) "
        "ON statement_versions TO ledgerflow_app"
    )
    op.execute("GRANT SELECT, INSERT ON reconciliation_runs TO ledgerflow_app")
    op.execute(
        "GRANT UPDATE (status, input_fingerprint, grace_pending_allowed, counts, "
        "provider_closing_minor, application_closing_minor, difference_minor, "
        "unmatched_provider_minor, unmatched_application_minor, open_material_exceptions, "
        "next_recheck_at, lease_until, completed_at) ON reconciliation_runs TO ledgerflow_app"
    )
    op.execute("GRANT SELECT, INSERT ON reconciliation_matches TO ledgerflow_app")
    op.execute("GRANT SELECT, INSERT ON reconciliation_exceptions TO ledgerflow_app")
    op.execute(
        "GRANT UPDATE (status, assigned_to_user_id, resolved_by_user_id, resolved_at, "
        "resolution_reason, evidence_run_id, last_seen_run_id) "
        "ON reconciliation_exceptions TO ledgerflow_app"
    )
    op.execute("GRANT SELECT, INSERT ON reconciliation_exception_history TO ledgerflow_app")
    op.execute("GRANT SELECT, INSERT ON statement_imports TO ledgerflow_app")
    op.execute(
        "GRANT UPDATE (status, existing, statement_id, errors, csv_text, lease_until, completed_at) "
        "ON statement_imports TO ledgerflow_app"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_reconciliation_match_guard ON reconciliation_matches")
    op.execute("DROP FUNCTION IF EXISTS ledgerflow_reconciliation_match_guard()")
    op.execute("DROP TRIGGER IF EXISTS trg_reconciliation_run_guard ON reconciliation_runs")
    op.execute("DROP FUNCTION IF EXISTS ledgerflow_reconciliation_run_guard()")
    op.execute("DROP TRIGGER IF EXISTS trg_statement_line_guard ON statement_lines")
    op.execute("DROP FUNCTION IF EXISTS ledgerflow_statement_line_guard()")
    op.execute("DROP TRIGGER IF EXISTS trg_statement_version_guard ON statement_versions")
    op.execute("DROP FUNCTION IF EXISTS ledgerflow_statement_version_guard()")
    op.drop_constraint("fk_statement_latest_run_scope", "statement_versions", type_="foreignkey")
    op.drop_constraint("fk_statement_superseded_scope", "statement_versions", type_="foreignkey")
    op.drop_constraint(
        "fk_reconciliation_match_exception_scope", "reconciliation_matches", type_="foreignkey"
    )
    op.drop_index("ix_statement_imports_merchant_created", table_name="statement_imports")
    op.drop_index("ix_statement_imports_due", table_name="statement_imports")
    op.drop_table("statement_imports")
    op.drop_table("reconciliation_exception_history")
    op.drop_index(
        "ix_reconciliation_exceptions_merchant_created", table_name="reconciliation_exceptions"
    )
    op.drop_index(
        "uq_reconciliation_exception_open_reference_kind", table_name="reconciliation_exceptions"
    )
    op.drop_index("ix_reconciliation_exceptions_hold", table_name="reconciliation_exceptions")
    op.drop_table("reconciliation_exceptions")
    op.drop_index("ix_reconciliation_matches_run_reason", table_name="reconciliation_matches")
    op.drop_table("reconciliation_matches")
    op.drop_index("ix_reconciliation_runs_merchant_created", table_name="reconciliation_runs")
    op.drop_index("ix_reconciliation_runs_due", table_name="reconciliation_runs")
    op.drop_table("reconciliation_runs")
    op.drop_index("ix_statement_lines_reference", table_name="statement_lines")
    op.drop_table("statement_lines")
    op.drop_index("ix_statement_versions_latest", table_name="statement_versions")
    op.drop_index("ix_statement_versions_merchant_created", table_name="statement_versions")
    op.drop_table("statement_versions")
