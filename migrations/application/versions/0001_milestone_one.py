"""Frozen initial application schema and ledger invariants."""

# SQL DDL in this immutable baseline is intentionally kept as literal statements.
# ruff: noqa: E501

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

STATEMENTS = [
    """
CREATE TABLE organisations (
    id VARCHAR(40) NOT NULL,
    name VARCHAR(160) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT pk_organisations PRIMARY KEY (id)
)
""",
    """
CREATE TABLE merchants (
    id VARCHAR(40) NOT NULL,
    organisation_id VARCHAR(40) NOT NULL,
    name VARCHAR(160) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT pk_merchants PRIMARY KEY (id),
    CONSTRAINT uq_merchants_id_org UNIQUE (id, organisation_id),
    CONSTRAINT fk_merchants_organisation_id_organisations FOREIGN KEY(organisation_id) REFERENCES organisations (id)
)
""",
    """
CREATE TABLE accounts (
    id VARCHAR(40) NOT NULL,
    organisation_id VARCHAR(40) NOT NULL,
    merchant_id VARCHAR(40) NOT NULL,
    currency VARCHAR(3) NOT NULL,
    code VARCHAR(40) NOT NULL,
    account_type VARCHAR(20) NOT NULL,
    CONSTRAINT pk_accounts PRIMARY KEY (id),
    CONSTRAINT fk_accounts_merchant_id_merchants FOREIGN KEY(merchant_id, organisation_id) REFERENCES merchants (id, organisation_id),
    CONSTRAINT uq_accounts_scope_currency UNIQUE (id, merchant_id, currency),
    CONSTRAINT uq_accounts_merchant_code UNIQUE (merchant_id, currency, code),
    CONSTRAINT ck_accounts_gbp CHECK (currency = 'GBP'),
    CONSTRAINT ck_accounts_code CHECK (code IN ('provider_clearing','merchant_payable','platform_fee_revenue')),
    CONSTRAINT ck_accounts_type CHECK (account_type IN ('asset','liability','revenue'))
)
""",
    """
CREATE TABLE api_keys (
    id VARCHAR(40) NOT NULL,
    organisation_id VARCHAR(40) NOT NULL,
    merchant_id VARCHAR(40) NOT NULL,
    key_digest BYTEA NOT NULL,
    scopes JSON NOT NULL,
    revoked_at TIMESTAMP WITH TIME ZONE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT pk_api_keys PRIMARY KEY (id),
    CONSTRAINT fk_api_keys_merchant_id_merchants FOREIGN KEY(merchant_id, organisation_id) REFERENCES merchants (id, organisation_id),
    CONSTRAINT uq_api_keys_digest UNIQUE (key_digest)
)
""",
    """
CREATE TABLE audit_events (
    id VARCHAR(40) NOT NULL,
    organisation_id VARCHAR(40) NOT NULL,
    merchant_id VARCHAR(40) NOT NULL,
    actor_type VARCHAR(20) NOT NULL,
    actor_id VARCHAR(40) NOT NULL,
    action VARCHAR(100) NOT NULL,
    reason TEXT,
    object_type VARCHAR(40) NOT NULL,
    object_id VARCHAR(40) NOT NULL,
    correlation_id VARCHAR(40) NOT NULL,
    details JSON NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT pk_audit_events PRIMARY KEY (id),
    CONSTRAINT fk_audit_events_merchant_id_merchants FOREIGN KEY(merchant_id, organisation_id) REFERENCES merchants (id, organisation_id),
    CONSTRAINT audit_actor_type CHECK (actor_type IN ('api_key','user','system'))
)
""",
    """
CREATE TABLE idempotency_records (
    id VARCHAR(40) NOT NULL,
    organisation_id VARCHAR(40) NOT NULL,
    merchant_id VARCHAR(40) NOT NULL,
    method VARCHAR(12) NOT NULL,
    action_path VARCHAR(255) NOT NULL,
    key VARCHAR(255) NOT NULL,
    fingerprint BYTEA NOT NULL,
    response_status INTEGER NOT NULL,
    response_body JSON NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT pk_idempotency_records PRIMARY KEY (id),
    CONSTRAINT fk_idempotency_records_merchant_id_merchants FOREIGN KEY(merchant_id, organisation_id) REFERENCES merchants (id, organisation_id),
    CONSTRAINT uq_idempotency_scope_key UNIQUE (merchant_id, method, action_path, key)
)
""",
    """
CREATE TABLE payments (
    id VARCHAR(40) NOT NULL,
    organisation_id VARCHAR(40) NOT NULL,
    merchant_id VARCHAR(40) NOT NULL,
    order_reference VARCHAR(100) NOT NULL,
    amount_minor BIGINT NOT NULL,
    currency VARCHAR(3) NOT NULL,
    payment_method VARCHAR(32) NOT NULL,
    fee_minor BIGINT NOT NULL,
    fee_rule VARCHAR(80) NOT NULL,
    status VARCHAR(24) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT pk_payments PRIMARY KEY (id),
    CONSTRAINT fk_payments_merchant_id_merchants FOREIGN KEY(merchant_id, organisation_id) REFERENCES merchants (id, organisation_id),
    CONSTRAINT uq_payments_merchant_order UNIQUE (merchant_id, order_reference),
    CONSTRAINT uq_payments_scope_currency UNIQUE (id, merchant_id, organisation_id, currency),
    CONSTRAINT ck_payments_amount_range CHECK (amount_minor BETWEEN 1 AND 10000000000),
    CONSTRAINT ck_payments_fee_nonnegative CHECK (fee_minor >= 0),
    CONSTRAINT ck_payments_gbp CHECK (currency = 'GBP'),
    CONSTRAINT ck_payments_status CHECK (status IN ('accepted','processing','unknown','succeeded','failed'))
)
""",
    """
CREATE TABLE operations (
    id VARCHAR(40) NOT NULL,
    organisation_id VARCHAR(40) NOT NULL,
    merchant_id VARCHAR(40) NOT NULL,
    payment_id VARCHAR(40) NOT NULL,
    provider_reference VARCHAR(64) NOT NULL,
    kind VARCHAR(20) NOT NULL,
    amount_minor BIGINT NOT NULL,
    currency VARCHAR(3) NOT NULL,
    status VARCHAR(24) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT pk_operations PRIMARY KEY (id),
    CONSTRAINT fk_operations_payment_id_payments FOREIGN KEY(payment_id, merchant_id, organisation_id, currency) REFERENCES payments (id, merchant_id, organisation_id, currency),
    CONSTRAINT uq_operations_provider_reference UNIQUE (provider_reference),
    CONSTRAINT uq_operations_scope UNIQUE (id, merchant_id, organisation_id),
    CONSTRAINT uq_operations_scope_currency UNIQUE (id, merchant_id, organisation_id, currency),
    CONSTRAINT ck_operations_kind CHECK (kind IN ('capture','refund','payout')),
    CONSTRAINT ck_operations_status CHECK (status IN ('accepted','processing','unknown','succeeded','failed')),
    CONSTRAINT ck_operations_amount_range CHECK (amount_minor BETWEEN 1 AND 10000000000),
    CONSTRAINT ck_operations_gbp CHECK (currency = 'GBP')
)
""",
    """
CREATE TABLE journals (
    id VARCHAR(40) NOT NULL,
    organisation_id VARCHAR(40) NOT NULL,
    merchant_id VARCHAR(40) NOT NULL,
    operation_id VARCHAR(40) NOT NULL,
    event_reference VARCHAR(100) NOT NULL,
    currency VARCHAR(3) NOT NULL,
    finalised BOOLEAN NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT pk_journals PRIMARY KEY (id),
    CONSTRAINT fk_journals_operation_id_operations FOREIGN KEY(operation_id, merchant_id, organisation_id, currency) REFERENCES operations (id, merchant_id, organisation_id, currency),
    CONSTRAINT uq_journals_operation UNIQUE (operation_id),
    CONSTRAINT uq_journals_scope_currency UNIQUE (id, merchant_id, currency),
    CONSTRAINT ck_journals_gbp CHECK (currency = 'GBP')
)
""",
    """
CREATE TABLE outbox_events (
    id VARCHAR(40) NOT NULL,
    event_id VARCHAR(40) NOT NULL,
    organisation_id VARCHAR(40) NOT NULL,
    merchant_id VARCHAR(40) NOT NULL,
    operation_id VARCHAR(40) NOT NULL,
    event_type VARCHAR(100) NOT NULL,
    schema_version INTEGER NOT NULL,
    payload JSON NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT pk_outbox_events PRIMARY KEY (id),
    CONSTRAINT fk_outbox_events_operation_id_operations FOREIGN KEY(operation_id, merchant_id, organisation_id) REFERENCES operations (id, merchant_id, organisation_id),
    CONSTRAINT uq_outbox_events_event_id UNIQUE (event_id)
)
""",
    """
CREATE TABLE postings (
    id VARCHAR(40) NOT NULL,
    journal_id VARCHAR(40) NOT NULL,
    merchant_id VARCHAR(40) NOT NULL,
    account_id VARCHAR(40) NOT NULL,
    currency VARCHAR(3) NOT NULL,
    side VARCHAR(6) NOT NULL,
    amount_minor BIGINT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
    CONSTRAINT pk_postings PRIMARY KEY (id),
    CONSTRAINT fk_postings_journal_id_journals FOREIGN KEY(journal_id, merchant_id, currency) REFERENCES journals (id, merchant_id, currency),
    CONSTRAINT fk_postings_account_id_accounts FOREIGN KEY(account_id, merchant_id, currency) REFERENCES accounts (id, merchant_id, currency),
    CONSTRAINT ck_postings_amount_positive CHECK (amount_minor > 0),
    CONSTRAINT ck_postings_side CHECK (side IN ('debit','credit')),
    CONSTRAINT ck_postings_gbp CHECK (currency = 'GBP')
)
""",
    """
CREATE INDEX ix_payments_merchant_created_id ON payments (merchant_id, created_at, id)
""",
    """
CREATE INDEX ix_journals_merchant_created_id ON journals (merchant_id, created_at, id)
""",
    """
CREATE OR REPLACE FUNCTION ledgerflow_check_journal() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE jid text; jmerchant text; jcurrency text; is_final boolean; n bigint; d numeric; c numeric;
BEGIN
    IF TG_TABLE_NAME = 'journals' THEN jid := COALESCE(NEW.id, OLD.id); ELSE jid := COALESCE(NEW.journal_id, OLD.journal_id); END IF;
    SELECT merchant_id, currency, finalised INTO jmerchant, jcurrency, is_final FROM public.journals WHERE id=jid;
    IF NOT FOUND THEN RETURN NULL; END IF;
    IF NOT is_final THEN RAISE EXCEPTION 'journal_not_finalised' USING ERRCODE='23514'; END IF;
    SELECT count(*), coalesce(sum(amount_minor) FILTER (WHERE side='debit'),0), coalesce(sum(amount_minor) FILTER (WHERE side='credit'),0) INTO n,d,c FROM public.postings WHERE journal_id=jid;
    IF n < 2 OR d <> c THEN RAISE EXCEPTION 'journal_unbalanced_or_incomplete' USING ERRCODE='23514'; END IF;
    IF EXISTS (SELECT 1 FROM public.postings WHERE journal_id=jid AND (merchant_id<>jmerchant OR currency<>jcurrency OR amount_minor<=0)) THEN RAISE EXCEPTION 'journal_posting_mismatch' USING ERRCODE='23514'; END IF;
    RETURN NULL;
END
$$
""",
    """
CREATE CONSTRAINT TRIGGER journal_deferred_check
    AFTER INSERT OR UPDATE
    ON public.journals
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION public.ledgerflow_check_journal()
""",
    """
CREATE CONSTRAINT TRIGGER posting_deferred_check
    AFTER INSERT
    ON public.postings
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW
    EXECUTE FUNCTION public.ledgerflow_check_journal()
""",
    """
CREATE OR REPLACE FUNCTION ledgerflow_block_final_posting() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    jid text;
BEGIN
    jid := CASE WHEN TG_OP = 'DELETE' THEN
        OLD.journal_id ELSE NEW.journal_id END;
        IF EXISTS (SELECT 1 FROM public.journals WHERE id=jid AND finalised) THEN
            RAISE EXCEPTION 'journal_finalised' USING ERRCODE='23514';
        END IF;
        IF TG_OP='DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END
$$
""",
    """
CREATE TRIGGER posting_final_guard
    BEFORE INSERT OR UPDATE OR DELETE
    ON public.postings
    FOR EACH ROW
    EXECUTE FUNCTION public.ledgerflow_block_final_posting()
""",
    """
CREATE OR REPLACE FUNCTION ledgerflow_block_journal_mutation() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF TG_OP='DELETE' OR OLD.finalised OR (to_jsonb(NEW) - 'finalised') <> (to_jsonb(OLD) - 'finalised') THEN
        RAISE EXCEPTION 'journal_immutable' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END
$$
""",
    """
CREATE TRIGGER journal_immutable_guard
    BEFORE UPDATE OR DELETE
    ON public.journals
    FOR EACH ROW
    EXECUTE FUNCTION public.ledgerflow_block_journal_mutation()
""",
    """
CREATE OR REPLACE FUNCTION ledgerflow_block_truncate() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'truncate_forbidden' USING ERRCODE='23514';
END
$$
""",
    """
CREATE TRIGGER journal_truncate_guard
    BEFORE TRUNCATE
    ON public.journals
    FOR EACH STATEMENT
    EXECUTE FUNCTION public.ledgerflow_block_truncate()
""",
    """
CREATE TRIGGER posting_truncate_guard
    BEFORE TRUNCATE
    ON public.postings
    FOR EACH STATEMENT
    EXECUTE FUNCTION public.ledgerflow_block_truncate()
""",
    """
CREATE OR REPLACE FUNCTION ledgerflow_post_journal(p_id text,p_org text,p_merchant text,p_operation text,p_event text,p_currency text,p_postings jsonb) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    row jsonb;
BEGIN
    INSERT INTO public.journals(id,organisation_id,merchant_id,operation_id,event_reference,currency,finalised) VALUES(p_id,p_org,p_merchant,p_operation,p_event,p_currency,false);
    FOR row IN SELECT value FROM jsonb_array_elements(p_postings) LOOP
        INSERT INTO public.postings(id,journal_id,merchant_id,account_id,currency,side,amount_minor) VALUES(row->>'id',p_id,p_merchant,row->>'account_id',p_currency,row->>'side',(row->>'amount_minor')::bigint);
    END LOOP;
    UPDATE public.journals SET finalised=true WHERE id=p_id;
END
$$
""",
    """
REVOKE ALL
    ON FUNCTION public.ledgerflow_post_journal(text,text,text,text,text,text,jsonb)
    FROM PUBLIC
""",
    """
GRANT USAGE ON SCHEMA public TO ledgerflow_app
""",
    """
GRANT SELECT, INSERT
    ON public.organisations,
        public.merchants,
        public.api_keys,
        public.payments,
        public.operations,
        public.idempotency_records,
        public.accounts,
        public.outbox_events,
        public.audit_events
    TO ledgerflow_app
""",
    """
GRANT UPDATE (revoked_at) ON public.api_keys TO ledgerflow_app
""",
    """
GRANT SELECT, INSERT ON public.audit_events TO ledgerflow_app
""",
    """
GRANT SELECT ON public.journals,public.postings TO ledgerflow_app
""",
    """
GRANT
    EXECUTE ON FUNCTION public.ledgerflow_post_journal(text,text,text,text,text,text,jsonb)
    TO ledgerflow_app
""",
    """
GRANT SELECT ON public.alembic_version TO ledgerflow_app
""",
]


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for name in (
        "outbox_events",
        "postings",
        "journals",
        "accounts",
        "audit_events",
        "idempotency_records",
        "operations",
        "payments",
        "api_keys",
        "merchants",
        "organisations",
    ):
        op.execute(f"DROP TABLE IF EXISTS public.{name} CASCADE")
    for name in (
        "ledgerflow_check_journal",
        "ledgerflow_block_final_posting",
        "ledgerflow_block_journal_mutation",
        "ledgerflow_block_truncate",
        "ledgerflow_post_journal",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS public.{name} CASCADE")
