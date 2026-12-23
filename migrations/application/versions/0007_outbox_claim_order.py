"""Index unpublished outbox events in the order in which the relay claims them.

Revision ID: 0007_outbox_claim_order
Revises: 0006_demo_lab_and_showcase
"""

import sqlalchemy as sa
from alembic import op

revision = "0007_outbox_claim_order"
down_revision = "0006_demo_lab_and_showcase"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_outbox_unpublished_created",
        "outbox_events",
        ["created_at"],
        postgresql_where=sa.text("published_at IS NULL"),
    )
    op.drop_index("ix_outbox_unpublished_due", table_name="outbox_events")


def downgrade() -> None:
    op.create_index(
        "ix_outbox_unpublished_due",
        "outbox_events",
        ["next_attempt_at", "created_at"],
        postgresql_where=sa.text("published_at IS NULL"),
    )
    op.drop_index("ix_outbox_unpublished_created", table_name="outbox_events")
