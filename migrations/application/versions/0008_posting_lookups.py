"""Index postings by journal and by account.

The deferred balance check reads a journal's postings at every commit, and balances read an
account's postings. Both scanned the whole table.

Revision ID: 0008_posting_lookups
Revises: 0007_outbox_claim_order
"""

from alembic import op

revision = "0008_posting_lookups"
down_revision = "0007_outbox_claim_order"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_postings_journal", "postings", ["journal_id"])
    op.create_index("ix_postings_account_created", "postings", ["account_id", "created_at", "id"])


def downgrade() -> None:
    op.drop_index("ix_postings_account_created", table_name="postings")
    op.drop_index("ix_postings_journal", table_name="postings")
