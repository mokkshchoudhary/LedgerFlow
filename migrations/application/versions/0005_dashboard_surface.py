"""Dashboard fields for managed keys and financial decisions.

Revision ID: 0005_dashboard_surface
Revises: 0004_statement_reconciliation
"""

import sqlalchemy as sa
from alembic import op

revision = "0005_dashboard_surface"
down_revision = "0004_statement_reconciliation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "api_keys",
        sa.Column("label", sa.String(length=120), server_default="Legacy key", nullable=False),
    )
    op.add_column(
        "api_keys",
        sa.Column("prefix", sa.String(length=20), server_default="", nullable=False),
    )
    op.add_column(
        "memberships",
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.add_column("refunds", sa.Column("failure_code", sa.String(length=80), nullable=True))
    op.add_column("payouts", sa.Column("decided_by_user_id", sa.String(length=40), nullable=True))
    op.add_column("payouts", sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("payouts", sa.Column("failure_code", sa.String(length=80), nullable=True))
    op.create_foreign_key(
        "fk_payouts_decided_by_user_id_users", "payouts", "users", ["decided_by_user_id"], ["id"]
    )
    op.execute("GRANT UPDATE (label, prefix) ON api_keys TO ledgerflow_app")
    op.execute("GRANT UPDATE (failure_code) ON refunds TO ledgerflow_app")
    op.execute(
        "GRANT UPDATE (decided_by_user_id, decided_at, failure_code) ON payouts TO ledgerflow_app"
    )


def downgrade() -> None:
    op.drop_constraint("fk_payouts_decided_by_user_id_users", "payouts", type_="foreignkey")
    op.drop_column("payouts", "failure_code")
    op.drop_column("payouts", "decided_at")
    op.drop_column("payouts", "decided_by_user_id")
    op.drop_column("refunds", "failure_code")
    op.drop_column("memberships", "created_at")
    op.drop_column("api_keys", "prefix")
    op.drop_column("api_keys", "label")
