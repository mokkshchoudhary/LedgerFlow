"""Refund reservations, payouts and local operator identity."""

import sqlalchemy as sa
from alembic import op

revision = "0003_refunds_payouts_identity"
down_revision = "0002_reliable_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("api_keys", sa.Column("created_by_user_id", sa.String(40)))
    op.alter_column("operations", "payment_id", existing_type=sa.String(40), nullable=True)
    op.add_column("operations", sa.Column("refund_id", sa.String(40)))
    op.add_column("operations", sa.Column("payout_id", sa.String(40)))
    op.add_column("operations", sa.Column("requested_by_user_id", sa.String(40)))
    op.add_column("operations", sa.Column("requested_by_key_id", sa.String(40)))
    op.create_check_constraint(
        "ck_operations_parent_kind",
        "operations",
        "(kind='capture' AND payment_id IS NOT NULL AND refund_id IS NULL AND payout_id IS NULL) "
        "OR (kind='refund' AND payment_id IS NULL AND refund_id IS NOT NULL AND payout_id IS NULL) "
        "OR "
        "(kind='payout' AND payment_id IS NULL AND refund_id IS NULL AND payout_id IS NOT NULL)",
    )

    op.create_table(
        "users",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("username", sa.String(120), nullable=False),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("disabled_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("username", name="uq_users_username"),
    )
    op.create_table(
        "memberships",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("user_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("organisation_id", sa.String(40), nullable=False),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_memberships_user_id_users"),
        sa.ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_memberships_merchant_scope",
        ),
        sa.UniqueConstraint("user_id", "merchant_id", name="uq_membership_user_merchant"),
        sa.CheckConstraint(
            "role IN ('owner','operator','reviewer','viewer')", name="ck_membership_role"
        ),
        sa.Index("ix_memberships_merchant_role", "merchant_id", "role", "revoked_at"),
    )
    op.create_table(
        "user_sessions",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("user_id", sa.String(40), nullable=False),
        sa.Column("token_digest", sa.LargeBinary(32), nullable=False),
        sa.Column("csrf_digest", sa.LargeBinary(32), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "last_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_user_sessions_user_id_users"),
        sa.UniqueConstraint("token_digest", name="uq_user_session_digest"),
        sa.Index("ix_user_sessions_user_expiry", "user_id", "expires_at", "revoked_at"),
    )
    op.create_table(
        "login_attempts",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("account_key", sa.String(64), nullable=False),
        sa.Column("client_key", sa.String(64), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "window_started_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("account_key", "client_key", name="uq_login_attempt_bucket"),
        sa.CheckConstraint("attempts >= 0", name="ck_login_attempts_nonnegative"),
        sa.Index("ix_login_attempts_prune", "window_started_at"),
    )
    op.create_table(
        "refunds",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("organisation_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("payment_id", sa.String(40), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("requested_by_user_id", sa.String(40)),
        sa.Column("requested_by_key_id", sa.String(40)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["payment_id", "merchant_id", "organisation_id", "currency"],
            [
                "payments.id",
                "payments.merchant_id",
                "payments.organisation_id",
                "payments.currency",
            ],
            name="fk_refunds_payment_scope_currency",
        ),
        sa.ForeignKeyConstraint(
            ["requested_by_user_id"], ["users.id"], name="fk_refunds_requested_by_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["requested_by_key_id"], ["api_keys.id"], name="fk_refunds_requested_by_key_id_api_keys"
        ),
        sa.UniqueConstraint(
            "id", "merchant_id", "organisation_id", "currency", name="uq_refunds_scope_currency"
        ),
        sa.CheckConstraint("amount_minor BETWEEN 1 AND 10000000000", name="ck_refund_amount"),
        sa.CheckConstraint(
            "status IN ('accepted','processing','unknown','succeeded','failed')",
            name="ck_refund_status",
        ),
        sa.CheckConstraint("currency = 'GBP'", name="ck_refund_currency_gbp"),
        sa.Index("ix_refunds_merchant_created_id", "merchant_id", "created_at", "id"),
        sa.Index("ix_refunds_payment_status", "payment_id", "status"),
    )
    op.create_table(
        "payouts",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("organisation_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("requested_by_user_id", sa.String(40)),
        sa.Column("requested_by_key_id", sa.String(40)),
        sa.Column("approved_by_user_id", sa.String(40)),
        sa.Column("reason", sa.Text()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_payouts_merchant_scope",
        ),
        sa.ForeignKeyConstraint(
            ["requested_by_user_id"], ["users.id"], name="fk_payouts_requested_by_user_id_users"
        ),
        sa.ForeignKeyConstraint(
            ["requested_by_key_id"], ["api_keys.id"], name="fk_payouts_requested_by_key_id_api_keys"
        ),
        sa.ForeignKeyConstraint(
            ["approved_by_user_id"], ["users.id"], name="fk_payouts_approved_by_user_id_users"
        ),
        sa.UniqueConstraint(
            "id", "merchant_id", "organisation_id", "currency", name="uq_payouts_scope_currency"
        ),
        sa.CheckConstraint(
            "status IN ('awaiting_approval','accepted','processing','unknown','succeeded','failed',"
            "'rejected','expired')",
            name="ck_payout_status",
        ),
        sa.CheckConstraint("amount_minor BETWEEN 1 AND 10000000000", name="ck_payout_amount"),
        sa.CheckConstraint("currency = 'GBP'", name="ck_payout_currency_gbp"),
        sa.CheckConstraint(
            "approved_by_user_id IS NULL OR "
            "approved_by_user_id IS DISTINCT FROM requested_by_user_id",
            name="ck_payout_checker_distinct",
        ),
        # Nothing reaches the provider without a known requester and a second person.
        sa.CheckConstraint(
            "status IN ('awaiting_approval','rejected','expired') OR "
            "(approved_by_user_id IS NOT NULL AND requested_by_user_id IS NOT NULL)",
            name="ck_payout_two_people",
        ),
        sa.Index("ix_payouts_merchant_created_id", "merchant_id", "created_at", "id"),
        sa.Index("ix_payouts_due", "status", "expires_at", "id"),
    )
    op.create_foreign_key(
        "fk_api_keys_created_by_user_id_users", "api_keys", "users", ["created_by_user_id"], ["id"]
    )
    op.create_foreign_key(
        "fk_operations_requested_by_user_id_users",
        "operations",
        "users",
        ["requested_by_user_id"],
        ["id"],
    )
    op.create_foreign_key(
        "fk_operations_requested_by_key_id_api_keys",
        "operations",
        "api_keys",
        ["requested_by_key_id"],
        ["id"],
    )
    op.create_foreign_key(
        "fk_operations_refund_scope_currency",
        "operations",
        "refunds",
        ["refund_id", "merchant_id", "organisation_id", "currency"],
        ["id", "merchant_id", "organisation_id", "currency"],
    )
    op.create_foreign_key(
        "fk_operations_payout_scope_currency",
        "operations",
        "payouts",
        ["payout_id", "merchant_id", "organisation_id", "currency"],
        ["id", "merchant_id", "organisation_id", "currency"],
    )
    op.create_table(
        "reservations",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("organisation_id", sa.String(40), nullable=False),
        sa.Column("merchant_id", sa.String(40), nullable=False),
        sa.Column("refund_id", sa.String(40)),
        sa.Column("payout_id", sa.String(40)),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_by_user_id", sa.String(40)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("changed_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["merchant_id", "organisation_id"],
            ["merchants.id", "merchants.organisation_id"],
            name="fk_reservations_merchant_scope",
        ),
        sa.ForeignKeyConstraint(
            ["refund_id", "merchant_id", "organisation_id", "currency"],
            ["refunds.id", "refunds.merchant_id", "refunds.organisation_id", "refunds.currency"],
            name="fk_reservations_refund_scope_currency",
        ),
        sa.ForeignKeyConstraint(
            ["payout_id", "merchant_id", "organisation_id", "currency"],
            ["payouts.id", "payouts.merchant_id", "payouts.organisation_id", "payouts.currency"],
            name="fk_reservations_payout_scope_currency",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], name="fk_reservations_created_by_user_id_users"
        ),
        sa.CheckConstraint(
            "status IN ('active','consumed','released')", name="ck_reservation_status"
        ),
        sa.CheckConstraint("amount_minor BETWEEN 1 AND 10000000000", name="ck_reservation_amount"),
        sa.CheckConstraint("currency = 'GBP'", name="ck_reservations_currency_gbp"),
        sa.CheckConstraint(
            "(refund_id IS NULL) <> (payout_id IS NULL)", name="ck_reservation_one_owner"
        ),
    )
    op.create_index(
        "uq_reservation_refund_once",
        "reservations",
        ["refund_id"],
        unique=True,
        postgresql_where=sa.text("refund_id IS NOT NULL"),
    )
    op.create_index(
        "uq_reservation_payout_once",
        "reservations",
        ["payout_id"],
        unique=True,
        postgresql_where=sa.text("payout_id IS NOT NULL"),
    )
    op.create_index(
        "ix_reservations_merchant_status", "reservations", ["merchant_id", "status", "id"]
    )
    op.create_index("ix_reservations_refund_status", "reservations", ["refund_id", "status"])
    op.create_index("ix_reservations_payout_status", "reservations", ["payout_id", "status"])

    # A SELECT FOR UPDATE needs an UPDATE privilege. This CHECK-constrained column is never written.
    op.add_column(
        "accounts", sa.Column("lock_version", sa.Integer(), nullable=False, server_default="0")
    )
    op.create_check_constraint("ck_accounts_lock_version_zero", "accounts", "lock_version = 0")
    op.execute("""
        CREATE FUNCTION ledgerflow_reservation_transition_guard() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.id IS DISTINCT FROM OLD.id
             OR NEW.organisation_id IS DISTINCT FROM OLD.organisation_id
             OR NEW.merchant_id IS DISTINCT FROM OLD.merchant_id
             OR NEW.refund_id IS DISTINCT FROM OLD.refund_id
             OR NEW.payout_id IS DISTINCT FROM OLD.payout_id
             OR NEW.currency IS DISTINCT FROM OLD.currency
             OR NEW.amount_minor IS DISTINCT FROM OLD.amount_minor
             OR NEW.created_by_user_id IS DISTINCT FROM OLD.created_by_user_id
             OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
            RAISE EXCEPTION 'reservation identity and amount are immutable';
          END IF;
          IF OLD.status <> 'active' OR NEW.status NOT IN ('consumed','released') THEN
            RAISE EXCEPTION 'reservation transition is not allowed';
          END IF;
          RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER trg_reservation_transition_guard
        BEFORE UPDATE ON reservations
        FOR EACH ROW EXECUTE FUNCTION ledgerflow_reservation_transition_guard()
    """)

    op.execute(
        "GRANT SELECT, INSERT ON users, memberships, user_sessions, login_attempts "
        "TO ledgerflow_app"
    )
    op.execute("GRANT UPDATE (disabled_at) ON users TO ledgerflow_app")
    op.execute("GRANT UPDATE (role, revoked_at) ON memberships TO ledgerflow_app")
    op.execute("GRANT UPDATE (last_seen_at, revoked_at) ON user_sessions TO ledgerflow_app")
    op.execute("GRANT UPDATE (attempts, window_started_at) ON login_attempts TO ledgerflow_app")
    op.execute("GRANT DELETE ON login_attempts TO ledgerflow_app")
    op.execute("GRANT SELECT, INSERT ON refunds, payouts, reservations TO ledgerflow_app")
    op.execute("GRANT UPDATE (status) ON refunds TO ledgerflow_app")
    op.execute("GRANT UPDATE (status, approved_by_user_id, reason) ON payouts TO ledgerflow_app")
    op.execute("GRANT UPDATE (status, changed_at) ON reservations TO ledgerflow_app")
    op.execute("GRANT UPDATE (lock_version) ON accounts TO ledgerflow_app")
    # The retry resolver schedules an unknown provider operation for its next check.
    op.execute("GRANT UPDATE (next_check_at) ON operations TO ledgerflow_app")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_reservation_transition_guard ON reservations")
    op.execute("DROP FUNCTION IF EXISTS ledgerflow_reservation_transition_guard()")
    for name in (
        "ix_reservations_payout_status",
        "ix_reservations_refund_status",
        "ix_reservations_merchant_status",
        "uq_reservation_payout_once",
        "uq_reservation_refund_once",
    ):
        op.drop_index(name, table_name="reservations")
    op.drop_table("reservations")
    for name in (
        "fk_operations_payout_scope_currency",
        "fk_operations_refund_scope_currency",
        "fk_operations_requested_by_key_id_api_keys",
        "fk_operations_requested_by_user_id_users",
    ):
        op.drop_constraint(name, "operations", type_="foreignkey")
    op.drop_constraint("fk_api_keys_created_by_user_id_users", "api_keys", type_="foreignkey")
    op.drop_table("payouts")
    op.drop_table("refunds")
    op.drop_table("login_attempts")
    op.drop_table("user_sessions")
    op.drop_table("memberships")
    op.drop_table("users")
    op.drop_constraint("ck_accounts_lock_version_zero", "accounts", type_="check")
    op.drop_column("accounts", "lock_version")
    for column in ("requested_by_key_id", "requested_by_user_id", "payout_id", "refund_id"):
        op.drop_column("operations", column)
    op.drop_column("api_keys", "created_by_user_id")
    op.drop_constraint("ck_operations_parent_kind", "operations", type_="check")
    op.alter_column("operations", "payment_id", existing_type=sa.String(40), nullable=False)
