import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from ledgerflow.api.app import create_app
from ledgerflow.ids import new_id
from ledgerflow.ledger.postings import post_capture, post_payout, post_refund
from ledgerflow.persistence.models import (
    Account,
    ApiKey,
    Journal,
    Merchant,
    Operation,
    Organisation,
    OutboxEvent,
    Payment,
    Payout,
    Posting,
    Refund,
    User,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def client(db):
    return TestClient(create_app(db["settings"], db["factory"]))


def _headers(key, idem):
    return {"Authorization": f"Bearer {key}", "Idempotency-Key": idem}


def test_concurrent_identical_request_is_one_command(db, client):
    body = {
        "order_reference": "WB-1042",
        "amount_minor": 12500,
        "currency": "GBP",
        "payment_method": "sim_success",
    }
    idem = "willow-WB-1042-capture-1"

    def send(_):
        response = client.post(
            f"/v1/merchants/{db['merchant']}/payments", headers=_headers(db["key"], idem), json=body
        )
        return response.status_code, response.json()

    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(send, range(24)))
    assert len(set((status, str(payload)) for status, payload in results)) == 1
    assert all(status == 202 for status, _ in results)
    with db["factory"]() as session:
        assert session.scalar(select(func.count()).select_from(Payment)) == 1
        assert session.scalar(select(func.count()).select_from(Operation)) == 1
        assert session.scalar(select(func.count()).select_from(OutboxEvent)) == 1


def test_idempotency_reuse_and_order_conflict(db, client):
    url = f"/v1/merchants/{db['merchant']}/payments"
    base = {
        "order_reference": "WB-1042",
        "amount_minor": 12500,
        "currency": "GBP",
        "payment_method": "sim_success",
    }
    assert client.post(url, headers=_headers(db["key"], "key-one"), json=base).status_code == 202
    changed = {**base, "amount_minor": 12501}
    response = client.post(url, headers=_headers(db["key"], "key-one"), json=changed)
    assert (
        response.status_code == 409 and response.json()["error"]["code"] == "idempotency_key_reuse"
    )
    # A second valid credential with another key still cannot recapture the order.
    with db["factory"].begin() as session:
        raw, digest = __import__("ledgerflow.auth.keys", fromlist=["issue_key"]).issue_key()
        session.add(
            ApiKey(
                id=new_id("key"),
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                key_digest=digest,
                scopes=["payments:write"],
            )
        )
    second = client.post(url, headers=_headers(raw, "key-two"), json=base)
    assert second.status_code == 409 and second.json()["error"]["code"] == "order_already_submitted"


def test_auth_matrix_and_tenant_isolation(db, client):
    url = f"/v1/merchants/{db['merchant']}/payments"
    body = {
        "order_reference": "ORDER",
        "amount_minor": 24,
        "currency": "GBP",
        "payment_method": "sim_success",
    }
    assert client.post(url, json=body).status_code == 401
    assert client.post(url, headers=_headers("lfk_invalid", "x"), json=body).status_code == 401
    assert (
        client.post(
            url, headers={**_headers(db["key"], "x"), "x-unused": "x"}, json=body
        ).status_code
        == 202
    )
    with db["factory"].begin() as session:
        org2 = Organisation(id=new_id("org"), name="Other")
        session.add(org2)
        session.flush()
        merchant2 = Merchant(id=new_id("mer"), organisation_id=org2.id, name="Other")
        session.add(merchant2)
        session.flush()
        raw, digest = __import__("ledgerflow.auth.keys", fromlist=["issue_key"]).issue_key()
        session.add(
            ApiKey(
                id=new_id("key"),
                organisation_id=org2.id,
                merchant_id=merchant2.id,
                key_digest=digest,
                scopes=["payments:write"],
            )
        )
        foreign = merchant2.id
    assert (
        client.post(
            f"/v1/merchants/{foreign}/payments", headers=_headers(db["key"], "x"), json=body
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/v1/merchants/{db['merchant']}/balances", headers={"Authorization": f"Bearer {raw}"}
        ).status_code
        == 404
    )


def test_strict_body_and_permission_status(db, client):
    url = f"/v1/merchants/{db['merchant']}/payments"
    headers = _headers(db["key"], "x")
    assert (
        client.post(
            url,
            headers=headers,
            json={
                "order_reference": "x",
                "amount_minor": True,
                "currency": "GBP",
                "payment_method": "sim_success",
            },
        ).status_code
        == 422
    )
    assert (
        client.post(
            url,
            headers=headers,
            json={
                "order_reference": "x",
                "amount_minor": 24.0,
                "currency": "GBP",
                "payment_method": "sim_success",
            },
        ).status_code
        == 422
    )
    assert (
        client.post(
            url,
            headers=headers,
            json={
                "order_reference": "x",
                "amount_minor": 24,
                "currency": "GBP",
                "payment_method": "sim_success",
                "card": "anything",
            },
        ).status_code
        == 422
    )
    with db["factory"].begin() as session:
        raw, digest = __import__("ledgerflow.auth.keys", fromlist=["issue_key"]).issue_key()
        session.add(
            ApiKey(
                id=new_id("key"),
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                key_digest=digest,
                scopes=["payments:read"],
            )
        )
    assert (
        client.post(
            url,
            headers=_headers(raw, "read-only"),
            json={
                "order_reference": "y",
                "amount_minor": 24,
                "currency": "GBP",
                "payment_method": "sim_success",
            },
        ).status_code
        == 403
    )


def test_canonical_example_and_app_cannot_write_ledger(db):
    with db["factory"].begin() as session:
        maker, checker = new_id("usr"), new_id("usr")
        session.add_all(
            User(id=user, username=user, password_hash="x") for user in (maker, checker)
        )
        session.flush()
        payment = Payment(
            id=new_id("pay"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            order_reference="canon",
            amount_minor=12500,
            currency="GBP",
            payment_method="sim_success",
            fee_minor=250,
            fee_rule="2_percent_half_up_v1",
        )
        session.add(payment)
        session.flush()
        ids = []
        for kind, amount in (("capture", 12500), ("refund", 2500), ("payout", 9750)):
            refund = None
            payout = None
            if kind == "refund":
                refund = Refund(
                    id=new_id("rfd"),
                    organisation_id=db["org"],
                    merchant_id=db["merchant"],
                    payment_id=payment.id,
                    amount_minor=amount,
                    currency="GBP",
                    status="succeeded",
                )
                session.add(refund)
                session.flush()
            elif kind == "payout":
                payout = Payout(
                    id=new_id("pyo"),
                    organisation_id=db["org"],
                    merchant_id=db["merchant"],
                    amount_minor=amount,
                    currency="GBP",
                    status="succeeded",
                    requested_by_user_id=maker,
                    approved_by_user_id=checker,
                    expires_at=datetime.now(UTC) + timedelta(hours=1),
                )
                session.add(payout)
                session.flush()
            op = Operation(
                id=new_id("op"),
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                payment_id=payment.id if kind == "capture" else None,
                refund_id=refund.id if refund else None,
                payout_id=payout.id if payout else None,
                provider_reference=f"{kind}_{uuid4().hex}",
                kind=kind,
                amount_minor=amount,
                currency="GBP",
            )
            session.add(op)
            session.flush()
            fn = {"capture": post_capture, "refund": post_refund, "payout": post_payout}[kind]
            ids.append(
                fn(
                    session,
                    organisation_id=db["org"],
                    merchant_id=db["merchant"],
                    operation_id=op.id,
                    event_reference=kind,
                    currency="GBP",
                    amount_minor=amount,
                )
            )
    with db["factory"]() as session:
        balances = session.execute(
            text(
                """SELECT a.code,
                sum(CASE WHEN p.side='debit' THEN p.amount_minor ELSE -p.amount_minor END)
                FROM accounts a JOIN postings p ON p.account_id=a.id
                WHERE a.merchant_id=:m GROUP BY a.code"""
            ),
            {"m": db["merchant"]},
        ).all()
        result = dict(balances)
        assert result == {
            "merchant_payable": 0,
            "platform_fee_revenue": -250,
            "provider_clearing": 250,
        }
        assert session.scalar(select(func.count()).select_from(Journal)) == 3
        assert session.scalar(select(func.count()).select_from(Posting)) == 7
        assert (
            session.scalar(text("SELECT sum(amount_minor) FROM postings WHERE side='debit'"))
            == 24750
        )
        assert (
            session.scalar(text("SELECT sum(amount_minor) FROM postings WHERE side='credit'"))
            == 24750
        )


def test_posting_database_constraints_and_owner_immutability(db):
    owner = create_engine(db["settings"].database_url("owner", db["database"]))
    with db["factory"].begin() as session:
        payment = Payment(
            id=new_id("pay"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            order_reference="constraint-test",
            amount_minor=100,
            currency="GBP",
            payment_method="sim_success",
            fee_minor=2,
            fee_rule="2_percent_half_up_v1",
        )
        session.add(payment)
        session.flush()
        operation = Operation(
            id=new_id("op"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            payment_id=payment.id,
            provider_reference=f"cap_{uuid4().hex}",
            kind="capture",
            amount_minor=100,
            currency="GBP",
        )
        session.add(operation)
        session.flush()
        accounts = session.scalars(
            select(Account).where(Account.merchant_id == db["merchant"])
        ).all()
        if not accounts:
            from ledgerflow.ledger.postings import ensure_accounts

            account_ids = ensure_accounts(session, db["org"], db["merchant"], "GBP")
        else:
            account_ids = {a.code: a.id for a in accounts}
        other_org = Organisation(id=new_id("org"), name="Foreign ledger owner")
        session.add(other_org)
        session.flush()
        other_merchant = Merchant(
            id=new_id("mer"), organisation_id=other_org.id, name="Foreign merchant"
        )
        session.add(other_merchant)
        session.flush()
        foreign_account = Account(
            id=new_id("acct"),
            organisation_id=other_org.id,
            merchant_id=other_merchant.id,
            currency="GBP",
            code="provider_clearing",
            account_type="asset",
        )
        session.add(foreign_account)
        session.flush()
        foreign_account_id = foreign_account.id
        op_id = operation.id
    with owner.begin() as connection:
        for posting_json in (
            "[]",
            f'[{{"id":"{new_id("pst")}","account_id":"{account_ids["provider_clearing"]}","side":"debit","amount_minor":100}}]',
            f'[{{"id":"{new_id("pst")}","account_id":"{account_ids["provider_clearing"]}","side":"debit","amount_minor":100}},{{"id":"{new_id("pst")}","account_id":"{account_ids["merchant_payable"]}","side":"credit","amount_minor":99}}]',
            json.dumps(
                [
                    {
                        "id": new_id("pst"),
                        "account_id": account_ids["provider_clearing"],
                        "side": "debit",
                        "amount_minor": 100,
                    },
                    {
                        "id": new_id("pst"),
                        "account_id": foreign_account_id,
                        "side": "credit",
                        "amount_minor": 100,
                    },
                ]
            ),
        ):
            with (
                pytest.raises(DBAPIError),
                connection.begin_nested(),
            ):
                connection.execute(
                    text(
                        "SELECT ledgerflow_post_journal(:j,:org,:m,:op,'invalid','GBP',"
                        "CAST(:rows AS jsonb))"
                    ),
                    {
                        "j": new_id("jrn"),
                        "org": db["org"],
                        "m": db["merchant"],
                        "op": op_id,
                        "rows": posting_json,
                    },
                )
                connection.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        journal_id = new_id("jrn")
        rows = [
            {
                "id": new_id("pst"),
                "account_id": account_ids["provider_clearing"],
                "side": "debit",
                "amount_minor": 100,
            },
            {
                "id": new_id("pst"),
                "account_id": account_ids["merchant_payable"],
                "side": "credit",
                "amount_minor": 98,
            },
            {
                "id": new_id("pst"),
                "account_id": account_ids["platform_fee_revenue"],
                "side": "credit",
                "amount_minor": 2,
            },
        ]
        connection.execute(
            text(
                "SELECT ledgerflow_post_journal(:j,:org,:m,:op,'valid','GBP',CAST(:rows AS jsonb))"
            ),
            {
                "j": journal_id,
                "org": db["org"],
                "m": db["merchant"],
                "op": op_id,
                "rows": json.dumps(rows),
            },
        )
    with pytest.raises(DBAPIError), owner.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO postings(id,journal_id,merchant_id,account_id,currency,side,"
                "amount_minor) VALUES(:id,:j,:m,:a,'GBP','debit',1)"
            ),
            {
                "id": new_id("pst"),
                "j": journal_id,
                "m": db["merchant"],
                "a": account_ids["provider_clearing"],
            },
        )
    owner.dispose()


def test_mid_write_failure_rolls_back_everything(db):
    payment_id = new_id("pay")
    with pytest.raises(IntegrityError), db["factory"].begin() as session:
        session.add(
            Payment(
                id=payment_id,
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                order_reference="must-rollback",
                amount_minor=250,
                currency="GBP",
                payment_method="sim_success",
                fee_minor=5,
                fee_rule="2_percent_half_up_v1",
            )
        )
        session.flush()
        session.add(
            Operation(
                id=new_id("op"),
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                payment_id=new_id("pay"),
                provider_reference=f"cap_{uuid4().hex}",
                kind="capture",
                amount_minor=250,
                currency="GBP",
            )
        )
        session.flush()
    with db["factory"]() as session:
        assert session.get(Payment, payment_id) is None


def test_app_role_has_no_ledger_mutations(db):
    for sql in (
        "INSERT INTO journals(id) VALUES('x')",
        "UPDATE journals SET finalised=false",
        "DELETE FROM postings",
        "TRUNCATE journals",
    ):
        with pytest.raises(Exception), db["factory"].begin() as session:
            session.execute(text(sql))


def test_head_schema_matches_models(disposable_database):
    name, settings = disposable_database
    engine = create_engine(settings.database_url("owner", name))
    from ledgerflow.persistence.models import Base

    with engine.connect() as connection:
        differences = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    inspector = inspect(engine)
    assert differences == []
    for table in Base.metadata.tables:
        names = [inspector.get_pk_constraint(table)["name"]]
        names += [item["name"] for item in inspector.get_unique_constraints(table)]
        names += [item["name"] for item in inspector.get_foreign_keys(table)]
        names += [item["name"] for item in inspector.get_check_constraints(table)]
        assert names and all(names)
    engine.dispose()


def test_owner_cannot_commit_open_journal_or_truncate_ledger(db):
    owner = create_engine(db["settings"].database_url("owner", db["database"]))
    with db["factory"].begin() as session:
        payment = Payment(
            id=new_id("pay"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            order_reference="open-journal",
            amount_minor=100,
            currency="GBP",
            payment_method="sim_success",
            fee_minor=2,
            fee_rule="2_percent_half_up_v1",
        )
        session.add(payment)
        session.flush()
        op = Operation(
            id=new_id("op"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            payment_id=payment.id,
            provider_reference=f"cap_{uuid4().hex}",
            kind="capture",
            amount_minor=100,
            currency="GBP",
        )
        session.add(op)
        session.flush()
        op_id = op.id
    with pytest.raises(DBAPIError), owner.begin() as connection:
        connection.execute(
            text(
                """INSERT INTO journals(
                        id,organisation_id,merchant_id,operation_id,event_reference,currency,finalised
                    ) VALUES(:id,:org,:merchant,:op,'open','GBP',false)"""
            ),
            {"id": new_id("jrn"), "org": db["org"], "merchant": db["merchant"], "op": op_id},
        )
    for table in ("journals", "postings"):
        with pytest.raises(DBAPIError), owner.begin() as connection:
            connection.execute(text(f"TRUNCATE TABLE {table}"))
    owner.dispose()


def test_database_checks_reject_invalid_payment_operation_and_account_values(db):
    owner = create_engine(db["settings"].database_url("owner", db["database"]))
    with db["factory"].begin() as session:
        payment = Payment(
            id=new_id("pay"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            order_reference="check-constraints",
            amount_minor=100,
            currency="GBP",
            payment_method="sim_success",
            fee_minor=2,
            fee_rule="2_percent_half_up_v1",
        )
        session.add(payment)
        session.flush()
        payment_id = payment.id
    attempts = [
        (
            """INSERT INTO payments(
                id,organisation_id,merchant_id,order_reference,amount_minor,currency,
                payment_method,fee_minor,fee_rule,status
            ) VALUES(:id,:org,:merchant,:order,100,'GBP','sim_success',2,'test','invalid')""",
            "pay",
        ),
        (
            """INSERT INTO payments(
                id,organisation_id,merchant_id,order_reference,amount_minor,currency,
                payment_method,fee_minor,fee_rule,status
            ) VALUES(:id,:org,:merchant,:order,100,'USD','sim_success',2,'test','accepted')""",
            "pay",
        ),
        (
            """INSERT INTO operations(
                id,organisation_id,merchant_id,payment_id,provider_reference,kind,amount_minor,
                currency,status
            ) VALUES(:id,:org,:merchant,:payment,:provider,'charge',100,'GBP','accepted')""",
            "op",
        ),
        (
            """INSERT INTO operations(
                id,organisation_id,merchant_id,payment_id,provider_reference,kind,amount_minor,
                currency,status
            ) VALUES(:id,:org,:merchant,:payment,:provider,'capture',100,'GBP','invalid')""",
            "op",
        ),
        (
            """INSERT INTO operations(
                id,organisation_id,merchant_id,payment_id,provider_reference,kind,amount_minor,
                currency,status
            ) VALUES(:id,:org,:merchant,:payment,:provider,'capture',0,'GBP','accepted')""",
            "op",
        ),
        (
            """INSERT INTO operations(
                id,organisation_id,merchant_id,payment_id,provider_reference,kind,amount_minor,
                currency,status
            ) VALUES(:id,:org,:merchant,:payment,:provider,'capture',100,'USD','accepted')""",
            "op",
        ),
        (
            """INSERT INTO accounts(
                id,organisation_id,merchant_id,currency,code,account_type
            ) VALUES(:id,:org,:merchant,'GBP','other','asset')""",
            "acct",
        ),
        (
            """INSERT INTO accounts(
                id,organisation_id,merchant_id,currency,code,account_type
            ) VALUES(:id,:org,:merchant,'GBP','provider_clearing','other')""",
            "acct",
        ),
    ]
    with owner.begin() as connection:
        for statement, prefix in attempts:
            with pytest.raises(DBAPIError), connection.begin_nested():
                values = {
                    "id": new_id(prefix),
                    "org": db["org"],
                    "merchant": db["merchant"],
                    "order": f"invalid-{uuid4().hex}",
                    "payment": payment_id,
                    "provider": f"cap_{uuid4().hex}",
                }
                connection.execute(text(statement), values)
    owner.dispose()


def test_audit_app_role_is_insert_read_only(db):
    with db["factory"].begin() as session:
        from ledgerflow.persistence.models import AuditEvent

        event = AuditEvent(
            id=new_id("aud"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            actor_type="system",
            actor_id="system",
            action="test",
            object_type="test",
            object_id="test",
            correlation_id=new_id("cor"),
            details={},
        )
        session.add(event)
        session.flush()
        event_id = event.id
    for statement in (
        "UPDATE audit_events SET action='changed' WHERE id=:id",
        "DELETE FROM audit_events WHERE id=:id",
    ):
        with pytest.raises(DBAPIError), db["factory"].begin() as session:
            session.execute(text(statement), {"id": event_id})


def test_first_account_creation_is_safe_under_concurrent_journals(db):
    with db["factory"].begin() as session:
        merchant = Merchant(id=new_id("mer"), organisation_id=db["org"], name="Race merchant")
        session.add(merchant)
        session.flush()
        race_merchant = merchant.id
        for index in range(2):
            payment = Payment(
                id=new_id("pay"),
                organisation_id=db["org"],
                merchant_id=race_merchant,
                order_reference=f"race-{index}",
                amount_minor=100,
                currency="GBP",
                payment_method="sim_success",
                fee_minor=2,
                fee_rule="2_percent_half_up_v1",
            )
            session.add(payment)
            session.flush()
            operation = Operation(
                id=new_id("op"),
                organisation_id=db["org"],
                merchant_id=race_merchant,
                payment_id=payment.id,
                provider_reference=f"cap_{uuid4().hex}",
                kind="capture",
                amount_minor=100,
                currency="GBP",
            )
            session.add(operation)
            session.flush()
            payment_ids = (operation.id, payment.id)
            if index == 0:
                first = payment_ids
            else:
                second = payment_ids

    def post(pair):
        with db["factory"].begin() as session:
            return post_capture(
                session,
                organisation_id=db["org"],
                merchant_id=race_merchant,
                operation_id=pair[0],
                event_reference=pair[1],
                currency="GBP",
                amount_minor=100,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        journals = list(pool.map(post, (first, second)))
    with db["factory"]() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Account)
                .where(Account.merchant_id == race_merchant)
            )
            == 3
        )
        assert (
            session.scalar(
                select(func.count()).select_from(Journal).where(Journal.id.in_(journals))
            )
            == 2
        )


def test_key_revocation_prevents_future_authentication(db, client):
    with db["factory"].begin() as session:
        key = session.scalar(select(ApiKey).where(ApiKey.merchant_id == db["merchant"]))
        key_id = key.id
    from datetime import UTC, datetime

    with db["factory"].begin() as session:
        session.get(ApiKey, key_id).revoked_at = datetime.now(UTC)
    response = client.get(
        f"/v1/merchants/{db['merchant']}/balances", headers={"Authorization": f"Bearer {db['key']}"}
    )
    assert response.status_code == 401


def test_paginated_journals_use_stable_timestamp_and_id_cursor(db, client):
    from datetime import UTC, datetime, timedelta

    base = datetime(2026, 1, 1, tzinfo=UTC)
    with db["factory"].begin() as session:
        payment_ids = []
        for index in range(3):
            payment = Payment(
                id=new_id("pay"),
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                order_reference=f"page-{index}",
                amount_minor=100,
                currency="GBP",
                payment_method="sim_success",
                fee_minor=2,
                fee_rule="2_percent_half_up_v1",
                created_at=base + timedelta(seconds=index),
            )
            session.add(payment)
            session.flush()
            op = Operation(
                id=new_id("op"),
                organisation_id=db["org"],
                merchant_id=db["merchant"],
                payment_id=payment.id,
                provider_reference=f"cap_{uuid4().hex}",
                kind="capture",
                amount_minor=100,
                currency="GBP",
            )
            session.add(op)
            session.flush()
            payment_ids.append(
                post_capture(
                    session,
                    organisation_id=db["org"],
                    merchant_id=db["merchant"],
                    operation_id=op.id,
                    event_reference=f"page-{index}",
                    currency="GBP",
                    amount_minor=100,
                )
            )
    headers = {"Authorization": f"Bearer {db['key']}"}
    url = f"/v1/merchants/{db['merchant']}/journals"
    first = client.get(url, params={"limit": 1}, headers=headers).json()
    remaining_original_ids = set(payment_ids) - {first["items"][0]["id"]}
    with db["factory"].begin() as session:
        payment = Payment(
            id=new_id("pay"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            order_reference="page-inserted",
            amount_minor=100,
            currency="GBP",
            payment_method="sim_success",
            fee_minor=2,
            fee_rule="2_percent_half_up_v1",
            created_at=base + timedelta(days=1),
        )
        session.add(payment)
        session.flush()
        op = Operation(
            id=new_id("op"),
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            payment_id=payment.id,
            provider_reference=f"cap_{uuid4().hex}",
            kind="capture",
            amount_minor=100,
            currency="GBP",
        )
        session.add(op)
        session.flush()
        post_capture(
            session,
            organisation_id=db["org"],
            merchant_id=db["merchant"],
            operation_id=op.id,
            event_reference="inserted",
            currency="GBP",
            amount_minor=100,
        )
    second = client.get(
        url, params={"limit": 1, "cursor": first["next_cursor"]}, headers=headers
    ).json()
    assert first["items"][0]["id"] != second["items"][0]["id"]
    assert second["items"][0]["id"] in remaining_original_ids
    assert client.get(url, params={"cursor": "garbage"}, headers=headers).status_code == 422
    assert client.get(url, params={"limit": 0}, headers=headers).status_code == 422


def test_request_body_cap_errors_and_unknown_routes_share_error_envelope(db, client):
    url = f"/v1/merchants/{db['merchant']}/payments"
    headers = _headers(db["key"], "too-large")
    response = client.post(url, headers=headers, content=b"{" + b" " * 17000)
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"
    missing = client.get("/no-such-route")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"
    method = client.put("/health/live")
    assert method.status_code == 405 and method.json()["error"]["code"] == "method_not_allowed"


def test_body_cap_applies_to_chunked_stream_and_rejects_bad_length(db, client):
    url = f"/v1/merchants/{db['merchant']}/payments"
    headers = _headers(db["key"], "chunked")

    def chunks():
        yield b"{" + (b" " * 9000)
        yield b" " * 9000

    chunked = client.post(url, headers=headers, content=chunks())
    assert chunked.status_code == 413
    assert chunked.json()["error"]["code"] == "request_too_large"
    bad_header = client.post(
        url, headers={**headers, "Content-Length": "not-a-number"}, content=b""
    )
    assert bad_header.status_code == 400
    assert bad_header.json()["error"]["code"] == "bad_request"


def test_api_datetimes_are_utc_z(db, client):
    response = client.post(
        f"/v1/merchants/{db['merchant']}/payments",
        headers=_headers(db["key"], "datetime-z"),
        json={
            "order_reference": "Z-time",
            "amount_minor": 100,
            "currency": "GBP",
            "payment_method": "sim_success",
        },
    )
    payment = client.get(
        response.json()["status_url"], headers={"Authorization": f"Bearer {db['key']}"}
    )
    assert payment.json()["created_at"].endswith("Z")


def test_validation_error_lists_safe_field_and_code(db, client):
    response = client.post(
        f"/v1/merchants/{db['merchant']}/payments",
        headers=_headers(db["key"], "invalid"),
        json={
            "order_reference": "x",
            "amount_minor": True,
            "currency": "GBP",
            "payment_method": "sim_success",
        },
    )
    assert response.status_code == 422
    details = response.json()["error"]["details"]
    assert {"field": "body.amount_minor", "code": "int_type"} in details
    assert "True" not in response.text
