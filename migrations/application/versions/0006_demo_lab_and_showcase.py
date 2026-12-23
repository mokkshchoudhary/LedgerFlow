"""Persist demo runs and add server-enforced showcase sessions.

Revision ID: 0006_demo_lab_and_showcase
Revises: 0005_dashboard_surface
"""

import sqlalchemy as sa
from alembic import op

revision = "0006_demo_lab_and_showcase"
down_revision = "0005_dashboard_surface"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "merchants",
        sa.Column("is_demo_run", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column(
        "user_sessions",
        sa.Column("session_kind", sa.String(length=20), server_default="standard", nullable=False),
    )
    op.create_check_constraint(
        "ck_user_session_kind", "user_sessions", "session_kind IN ('standard','showcase')"
    )

    op.create_table(
        "demo_runs",
        sa.Column("id", sa.String(length=40), primary_key=True),
        sa.Column("organisation_id", sa.String(length=40), nullable=False),
        sa.Column("merchant_id", sa.String(length=40), nullable=False),
        sa.Column("scenario", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="in_progress", nullable=False),
        sa.Column("created_by_user_id", sa.String(length=40), nullable=False),
        sa.Column("operator_user_id", sa.String(length=40), nullable=False),
        sa.Column("reviewer_user_id", sa.String(length=40), nullable=False),
        sa.Column("references", sa.JSON(), server_default=sa.text("'{}'"), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("lease_token", sa.String(length=40)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_demo_runs_merchant_tenant",
        ),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], name="fk_demo_runs_creator"),
        sa.ForeignKeyConstraint(["operator_user_id"], ["users.id"], name="fk_demo_runs_operator"),
        sa.ForeignKeyConstraint(["reviewer_user_id"], ["users.id"], name="fk_demo_runs_reviewer"),
        sa.UniqueConstraint("merchant_id", name="uq_demo_run_merchant"),
        sa.UniqueConstraint("id", "merchant_id", name="uq_demo_run_scope"),
        sa.CheckConstraint("scenario = 'lost-response'", name="ck_demo_scenario"),
        sa.CheckConstraint(
            "status IN ('in_progress','passed','failed')", name="ck_demo_run_status"
        ),
    )
    op.create_index("ix_demo_runs_created", "demo_runs", ["created_at", "id"])
    op.create_table(
        "demo_steps",
        sa.Column("id", sa.String(length=40), primary_key=True),
        sa.Column("run_id", sa.String(length=40), nullable=False),
        sa.Column("organisation_id", sa.String(length=40), nullable=False),
        sa.Column("merchant_id", sa.String(length=40), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(length=20), nullable=False),
        sa.Column("title", sa.String(length=100), nullable=False),
        sa.Column("why", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=20), server_default="locked", nullable=False),
        sa.Column("required_role", sa.String(length=20), server_default="operator", nullable=False),
        sa.Column("phase", sa.String(length=20), server_default="main", nullable=False),
        sa.Column("checks", sa.JSON(), server_default=sa.text("'[]'"), nullable=False),
        sa.Column("events", sa.JSON(), server_default=sa.text("'[]'"), nullable=False),
        sa.Column("evidence", sa.JSON(), server_default=sa.text("'[]'"), nullable=False),
        sa.Column("failure_sentence", sa.Text()),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("lease_token", sa.String(length=40)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["run_id", "merchant_id"],
            ["demo_runs.id", "demo_runs.merchant_id"],
            name="fk_demo_steps_run_scope",
        ),
        sa.ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_demo_steps_merchant_tenant",
        ),
        sa.UniqueConstraint("run_id", "number", name="uq_demo_step_number"),
        sa.CheckConstraint("number BETWEEN 1 AND 6", name="ck_demo_step_number"),
        sa.CheckConstraint(
            "status IN ('locked','ready','running','waiting','passed','failed')",
            name="ck_demo_step_status",
        ),
        sa.CheckConstraint("required_role IN ('operator','reviewer')", name="ck_demo_step_role"),
    )
    op.create_index("ix_demo_steps_run_status", "demo_steps", ["run_id", "status", "number"])
    op.execute("GRANT SELECT, INSERT ON demo_runs, demo_steps TO ledgerflow_app")
    op.execute(
        'GRANT UPDATE (status, "references", lease_until, lease_token, completed_at) '
        "ON demo_runs TO ledgerflow_app"
    )
    op.execute(
        "GRANT UPDATE (status, required_role, phase, checks, events, evidence, failure_sentence, "
        "attempt_count, lease_until, lease_token, started_at, completed_at) "
        "ON demo_steps TO ledgerflow_app"
    )

    # Cross-process demo waits use PostgreSQL notifications rather than sleep-based polling.
    op.execute("""
        CREATE FUNCTION ledgerflow_notify_operation_status() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.status IS DISTINCT FROM OLD.status
             AND EXISTS (
               SELECT 1 FROM merchants
               WHERE merchants.id = NEW.merchant_id AND merchants.is_demo_run
             ) THEN
            PERFORM pg_notify(
              'ledgerflow_operation_status',
              json_build_object('operation_id', NEW.id, 'status', NEW.status)::text
            );
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER trg_ledgerflow_operation_status_notify
        AFTER UPDATE OF status ON operations
        FOR EACH ROW EXECUTE FUNCTION ledgerflow_notify_operation_status()
    """)
    op.execute("""
        CREATE FUNCTION ledgerflow_notify_demo_progress() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.status IS DISTINCT FROM OLD.status OR NEW.phase IS DISTINCT FROM OLD.phase
             OR NEW.required_role IS DISTINCT FROM OLD.required_role THEN
            PERFORM pg_notify(
              'ledgerflow_demo_progress',
              json_build_object('run_id', NEW.run_id, 'step', NEW.number)::text
            );
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER trg_ledgerflow_demo_progress_notify
        AFTER UPDATE OF status, phase, required_role ON demo_steps
        FOR EACH ROW EXECUTE FUNCTION ledgerflow_notify_demo_progress()
    """)
    op.execute("""
        CREATE FUNCTION ledgerflow_notify_callback_receipt() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM merchants
            WHERE merchants.id = NEW.merchant_id AND merchants.is_demo_run
          ) THEN
            PERFORM pg_notify(
              'ledgerflow_callback_receipt',
              json_build_object(
                'operation_id', NEW.operation_id, 'merchant_id', NEW.merchant_id
              )::text
            );
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER trg_ledgerflow_callback_receipt_notify
        AFTER INSERT ON callback_receipts
        FOR EACH ROW EXECUTE FUNCTION ledgerflow_notify_callback_receipt()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_ledgerflow_demo_progress_notify ON demo_steps")
    op.execute("DROP FUNCTION IF EXISTS ledgerflow_notify_demo_progress()")
    op.execute("DROP TRIGGER IF EXISTS trg_ledgerflow_callback_receipt_notify ON callback_receipts")
    op.execute("DROP FUNCTION IF EXISTS ledgerflow_notify_callback_receipt()")
    op.execute("DROP TRIGGER IF EXISTS trg_ledgerflow_operation_status_notify ON operations")
    op.execute("DROP FUNCTION IF EXISTS ledgerflow_notify_operation_status()")
    op.drop_index("ix_demo_steps_run_status", table_name="demo_steps")
    op.drop_table("demo_steps")
    op.drop_index("ix_demo_runs_created", table_name="demo_runs")
    op.drop_table("demo_runs")
    op.drop_constraint("ck_user_session_kind", "user_sessions", type_="check")
    op.drop_column("user_sessions", "session_kind")
    op.drop_column("merchants", "is_demo_run")
