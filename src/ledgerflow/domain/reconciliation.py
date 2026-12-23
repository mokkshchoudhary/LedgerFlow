"""Statement validation, immutable imports, matching and exception transitions."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, func, insert, or_, select, text
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session, aliased

from ledgerflow.ids import new_id
from ledgerflow.persistence.models import (
    Account,
    AuditEvent,
    Journal,
    Membership,
    Merchant,
    Operation,
    Posting,
    ReconciliationException,
    ReconciliationExceptionHistory,
    ReconciliationMatch,
    ReconciliationRun,
    StatementImportJob,
    StatementLine,
    StatementVersion,
    User,
)

CSV_HEADER = ["line_id", "operation_reference", "kind", "amount_minor", "currency", "effective_at"]
MAX_CSV_BYTES = 1_048_576
MAX_STATEMENT_LINES = 10_000
MONEY_MAX_MINOR = 10_000_000_000
# Leaves room in 64 bits for every sum and difference a run computes.
BALANCE_MAX_MINOR = 10**15
FINISHED_STATUSES = ("clean", "pending", "exceptions", "failed")
REASONS = (
    "exact",
    "amount_mismatch",
    "missing_at_provider",
    "missing_locally",
    "duplicate",
    "timing_pending",
    "conflicting_identity",
)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ParsedLine:
    row_number: int
    line_id: str
    operation_reference: str
    kind: str
    amount_minor: int
    currency: str
    effective_at: datetime


@dataclass(frozen=True)
class CsvValidation:
    valid: bool
    errors: list[dict[str, Any]]
    line_count: int
    lines_total_minor: int
    lines: list[ParsedLine]


def _error(row: int | None, code: str, message: str) -> dict[str, Any]:
    value: dict[str, Any] = {"code": code, "message": message}
    if row is not None:
        value["row"] = row
    return value


def validate_statement_csv(
    csv_text: str,
    *,
    currency: str,
    opening_balance_minor: int,
    closing_balance_minor: int,
    period_start: datetime,
    period_end: datetime,
) -> CsvValidation:
    """Validate the complete source before any rows are persisted."""
    if len(csv_text.encode("utf-8")) > MAX_CSV_BYTES:
        return CsvValidation(
            False, [_error(None, "file_too_large", "CSV exceeds 1 MiB.")], 0, 0, []
        )
    if currency != "GBP":
        return CsvValidation(
            False, [_error(None, "unsupported_currency", "Only GBP is supported.")], 0, 0, []
        )
    if max(abs(opening_balance_minor), abs(closing_balance_minor)) > BALANCE_MAX_MINOR:
        return CsvValidation(
            False,
            [
                _error(
                    None,
                    "balance_out_of_range",
                    "Statement balance is outside the supported range.",
                )
            ],
            0,
            0,
            [],
        )
    if period_start.tzinfo is None or period_end.tzinfo is None or period_start >= period_end:
        return CsvValidation(
            False,
            [_error(None, "invalid_period", "Statement coverage must be a valid UTC interval.")],
            0,
            0,
            [],
        )
    start, end = period_start.astimezone(UTC), period_end.astimezone(UTC)
    reader = csv.reader(io.StringIO(csv_text, newline=""), strict=True)
    try:
        header = next(reader)
    except StopIteration:
        return CsvValidation(
            False, [_error(1, "missing_header", "CSV header is missing.")], 0, 0, []
        )
    except csv.Error:
        return CsvValidation(
            False, [_error(1, "malformed_csv", "CSV syntax is invalid.")], 0, 0, []
        )
    if header != CSV_HEADER:
        return CsvValidation(
            False,
            [_error(1, "invalid_header", "CSV header does not match the required columns.")],
            0,
            0,
            [],
        )

    errors: list[dict[str, Any]] = []
    lines: list[ParsedLine] = []
    seen_line_ids: set[str] = set()
    total = 0
    try:
        for row_number, row in enumerate(reader, start=2):
            if row_number - 1 > MAX_STATEMENT_LINES:
                errors.append(_error(row_number, "too_many_rows", "CSV exceeds 10000 data rows."))
                break
            if len(row) != len(CSV_HEADER):
                errors.append(
                    _error(
                        row_number,
                        "invalid_column_count",
                        "CSV row has an invalid number of columns.",
                    )
                )
                continue
            line_id, reference, kind, amount_text, row_currency, time_text = row
            if not line_id or len(line_id) > 120 or not re.fullmatch(r"[A-Za-z0-9._-]+", line_id):
                errors.append(_error(row_number, "invalid_line_id", "Line identifier is invalid."))
            elif line_id in seen_line_ids:
                errors.append(
                    _error(row_number, "duplicate_line_id", "Line identifier is duplicated.")
                )
            else:
                seen_line_ids.add(line_id)
            if (
                not reference
                or len(reference) > 100
                or not re.fullmatch(r"[A-Za-z0-9._-]+", reference)
            ):
                errors.append(
                    _error(
                        row_number, "invalid_operation_reference", "Operation reference is invalid."
                    )
                )
            if kind not in {"capture", "refund", "payout"}:
                errors.append(_error(row_number, "invalid_kind", "Movement kind is invalid."))
            amount: int | None = None
            if not re.fullmatch(r"-?(0|[1-9][0-9]*)", amount_text):
                errors.append(
                    _error(
                        row_number, "invalid_amount", "Amount must be an integer number of pence."
                    )
                )
            else:
                amount = int(amount_text)
                if abs(amount) > MONEY_MAX_MINOR:
                    errors.append(
                        _error(
                            row_number,
                            "amount_out_of_range",
                            "Amount is outside the supported range.",
                        )
                    )
                elif amount == 0:
                    errors.append(
                        _error(row_number, "zero_amount", "Zero-value movements are not supported.")
                    )
                elif (
                    kind == "capture" and amount < 0 or kind in {"refund", "payout"} and amount > 0
                ):
                    errors.append(
                        _error(
                            row_number,
                            "invalid_amount_sign",
                            "Movement sign does not match its kind.",
                        )
                    )
            if row_currency != currency or row_currency != "GBP":
                errors.append(
                    _error(
                        row_number,
                        "currency_mismatch",
                        "Movement currency does not match the statement.",
                    )
                )
            effective_at: datetime | None = None
            try:
                effective_at = datetime.fromisoformat(time_text.replace("Z", "+00:00"))
                if effective_at.tzinfo is None:
                    raise ValueError
                effective_at = effective_at.astimezone(UTC)
                if not start <= effective_at < end:
                    errors.append(
                        _error(
                            row_number,
                            "timestamp_outside_period",
                            "Movement time is outside statement coverage.",
                        )
                    )
            except ValueError:
                errors.append(
                    _error(
                        row_number, "invalid_timestamp", "Movement time must include a UTC offset."
                    )
                )
            if amount is not None:
                total += amount
                if (
                    effective_at is not None
                    and kind in {"capture", "refund", "payout"}
                    and row_currency == currency
                    and line_id
                    and reference
                ):
                    lines.append(
                        ParsedLine(
                            row_number, line_id, reference, kind, amount, row_currency, effective_at
                        )
                    )
    except csv.Error:
        errors.append(_error(reader.line_num or 2, "malformed_csv", "CSV syntax is invalid."))
    if len(lines) > MAX_STATEMENT_LINES:
        errors.append(_error(None, "too_many_rows", "CSV exceeds 10000 data rows."))
    expected_close = opening_balance_minor + total
    if expected_close != closing_balance_minor:
        errors.append(
            _error(
                None,
                "closing_balance_mismatch",
                "Opening balance plus movements does not equal closing balance.",
            )
        )
    return CsvValidation(not errors, errors, len(lines), total, lines if not errors else [])


def statement_csv_bytes(lines: list[dict[str, Any]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for line in lines:
        writer.writerow(
            [
                line[key]
                for key in (
                    "line_id",
                    "operation_reference",
                    "kind",
                    "amount_minor",
                    "currency",
                    "effective_at",
                )
            ]
        )
    return stream.getvalue().encode("utf-8")


def find_or_create_statement(
    session: Session,
    *,
    merchant_id: str,
    organisation_id: str,
    statement_identifier: str,
    revision: int,
    source: str,
    currency: str,
    opening_balance_minor: int,
    closing_balance_minor: int,
    period_start: datetime,
    period_end: datetime,
    checksum: str,
    lines: list[ParsedLine],
    actor_type: str,
    actor_id: str,
    user_id: str | None,
    correlation_id: str,
) -> tuple[StatementVersion, bool]:
    """Serialize imports for one coverage and apply idempotency/immutable revision rules."""
    scope = f"{merchant_id}|{currency}|{period_start.isoformat()}|{period_end.isoformat()}"
    identity_scope = f"{merchant_id}|{statement_identifier}"
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": identity_scope},
    )
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"), {"scope": scope}
    )
    same_revision = session.scalar(
        select(StatementVersion).where(
            StatementVersion.merchant_id == merchant_id,
            StatementVersion.statement_identifier == statement_identifier,
            StatementVersion.revision == revision,
        )
    )
    if same_revision:
        if (
            same_revision.checksum,
            same_revision.opening_balance_minor,
            same_revision.period_start,
            same_revision.period_end,
        ) != (checksum, opening_balance_minor, period_start, period_end):
            raise ValueError("statement_revision_conflict")
        return same_revision, True
    same_content = session.scalar(
        select(StatementVersion).where(
            StatementVersion.merchant_id == merchant_id,
            StatementVersion.currency == currency,
            StatementVersion.period_start == period_start,
            StatementVersion.period_end == period_end,
            StatementVersion.checksum == checksum,
            StatementVersion.opening_balance_minor == opening_balance_minor,
        )
    )
    if same_content:
        return same_content, True
    latest = session.scalar(
        select(StatementVersion)
        .where(
            StatementVersion.merchant_id == merchant_id,
            StatementVersion.statement_identifier == statement_identifier,
        )
        .order_by(StatementVersion.revision.desc())
        .limit(1)
    )
    if latest is not None and revision <= latest.revision:
        raise ValueError("statement_revision_conflict")
    row = StatementVersion(
        id=new_id("stm"),
        organisation_id=organisation_id,
        merchant_id=merchant_id,
        statement_identifier=statement_identifier,
        revision=revision,
        status="pending",
        source=source,
        currency=currency,
        opening_balance_minor=opening_balance_minor,
        closing_balance_minor=closing_balance_minor,
        period_start=period_start,
        period_end=period_end,
        checksum=checksum,
        line_count=len(lines),
        imported_by_type=actor_type,
        imported_by_id=actor_id,
        imported_by_user_id=user_id,
        errors=[],
    )
    session.add(row)
    session.flush()
    if lines:
        session.execute(
            insert(StatementLine),
            [
                {
                    "id": new_id("sln"),
                    "statement_version_id": row.id,
                    "merchant_id": merchant_id,
                    "row_number": line.row_number,
                    "line_id": line.line_id,
                    "operation_reference": line.operation_reference,
                    "kind": line.kind,
                    "amount_minor": line.amount_minor,
                    "currency": line.currency,
                    "effective_at": line.effective_at,
                }
                for line in lines
            ],
        )
    row.status = "imported"
    session.flush()
    if latest is not None:
        latest.superseded_by = row.id
    merchant = session.get(Merchant, merchant_id)
    session.add(
        AuditEvent(
            id=new_id("aud"),
            organisation_id=organisation_id,
            merchant_id=merchant_id,
            actor_type=actor_type,
            actor_id=actor_id,
            action="statement.imported",
            reason=source,
            object_type="statement",
            object_id=row.id,
            correlation_id=correlation_id,
            details={"revision": revision, "line_count": len(lines), "checksum": checksum},
        )
    )
    del merchant
    return row, False


def process_due_statement_imports(
    factory,
    *,
    fetch_simulator=None,
    now: datetime | None = None,
    batch_size: int = 10,
) -> int:
    """Claim and apply statement import jobs; statement and rows commit atomically."""
    current = now or datetime.now(UTC)
    processed = 0
    for _ in range(batch_size):
        with factory.begin() as session:
            job = session.scalar(
                select(StatementImportJob)
                .where(
                    or_(
                        StatementImportJob.status == "queued",
                        (StatementImportJob.status == "running")
                        & or_(
                            StatementImportJob.lease_until.is_(None),
                            StatementImportJob.lease_until <= current,
                        ),
                    )
                )
                .order_by(StatementImportJob.created_at, StatementImportJob.id)
                .limit(1)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
            if job is None:
                break
            job.status = "running"
            job.lease_until = current + timedelta(seconds=120)
            job_id = job.id
            source = job.source
            merchant_id = job.merchant_id
            requested_revision = job.requested_revision
            csv_text = job.csv_text
            identifier = job.statement_identifier
            currency = job.currency
            opening = job.opening_balance_minor
            closing = job.closing_balance_minor
            start = job.period_start
            end = job.period_end
            actor_type = job.actor_type
            actor_id = job.actor_id
            user_id = job.imported_by_user_id
            organisation_id = job.organisation_id
            correlation_id = job.correlation_id

        try:
            if source == "simulator":
                if fetch_simulator is None:
                    raise RuntimeError("statement_provider_unavailable")
                payload = fetch_simulator(merchant_id, start, end, requested_revision)
                raw_lines = payload.get("lines")
                if (
                    payload.get("merchant_id") != merchant_id
                    or payload.get("currency") != "GBP"
                    or not isinstance(raw_lines, list)
                    or len(raw_lines) > MAX_STATEMENT_LINES
                ):
                    raise RuntimeError("invalid_provider_statement")
                try:
                    start = datetime.fromisoformat(
                        payload["start"].replace("Z", "+00:00")
                    ).astimezone(UTC)
                    end = datetime.fromisoformat(payload["end"].replace("Z", "+00:00")).astimezone(
                        UTC
                    )
                    opening = payload["opening_balance_minor"]
                    closing = payload["closing_balance_minor"]
                    identifier = payload["statement_id"]
                    revision = payload["revision"]
                    currency = payload["currency"]
                    if type(revision) is not int or revision < 1:
                        raise ValueError
                    if type(opening) is not int or type(closing) is not int:
                        raise ValueError
                    if not all(
                        isinstance(line, dict)
                        and type(line.get("amount_minor")) is int
                        and isinstance(line.get("line_id"), str)
                        and isinstance(line.get("operation_reference"), str)
                        and isinstance(line.get("kind"), str)
                        and isinstance(line.get("currency"), str)
                        and isinstance(line.get("effective_at"), str)
                        for line in raw_lines
                    ):
                        raise ValueError
                    csv_text = statement_csv_bytes(raw_lines).decode("utf-8")
                    checksum = hashlib.sha256(csv_text.encode("utf-8")).hexdigest()
                    if payload.get("checksum") != checksum:
                        raise ValueError
                except (KeyError, TypeError, ValueError):
                    raise RuntimeError("invalid_provider_statement") from None
            else:
                revision = requested_revision
                checksum = hashlib.sha256((csv_text or "").encode("utf-8")).hexdigest()

            if (
                not isinstance(identifier, str)
                or not identifier
                or type(revision) is not int
                or revision < 1
                or not isinstance(currency, str)
                or type(opening) is not int
                or type(closing) is not int
                or csv_text is None
            ):
                raise RuntimeError("invalid_import_metadata")
            validation = validate_statement_csv(
                csv_text,
                currency=currency,
                opening_balance_minor=opening,
                closing_balance_minor=closing,
                period_start=start,
                period_end=end,
            )
            with factory.begin() as session:
                job = session.scalar(
                    select(StatementImportJob)
                    .where(StatementImportJob.id == job_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if job is None or job.status != "running":
                    continue
                if not validation.valid:
                    job.status = "rejected"
                    job.errors = validation.errors
                    job.csv_text = None
                    job.lease_until = None
                    job.completed_at = current
                else:
                    try:
                        statement, existing = find_or_create_statement(
                            session,
                            merchant_id=merchant_id,
                            organisation_id=organisation_id,
                            statement_identifier=identifier,
                            revision=revision,
                            source=source,
                            currency=currency,
                            opening_balance_minor=opening,
                            closing_balance_minor=closing,
                            period_start=start,
                            period_end=end,
                            checksum=checksum,
                            lines=validation.lines,
                            actor_type=actor_type,
                            actor_id=actor_id,
                            user_id=user_id,
                            correlation_id=correlation_id,
                        )
                    except ValueError as exc:
                        if str(exc) != "statement_revision_conflict":
                            raise
                        job.status = "rejected"
                        job.errors = [
                            _error(
                                None,
                                "statement_revision_conflict",
                                "Statement revision conflicts with an existing version.",
                            )
                        ]
                    else:
                        job.status = "imported"
                        job.existing = existing
                        job.statement_id = statement.id
                        job.errors = []
                    job.csv_text = None
                    job.lease_until = None
                    job.completed_at = current
            processed += 1
        except Exception as exc:  # provider/worker failures are sanitized job results
            code = (
                str(exc)
                if str(exc)
                in {
                    "statement_provider_unavailable",
                    "invalid_provider_statement",
                    "invalid_import_metadata",
                }
                else "statement_import_failed"
            )
            with factory.begin() as session:
                job = session.scalar(
                    select(StatementImportJob)
                    .where(StatementImportJob.id == job_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if job is not None and job.status == "running":
                    job.status = "failed"
                    job.errors = [_error(None, code, "Statement import could not be completed.")]
                    job.csv_text = None
                    job.lease_until = None
                    job.completed_at = current
            processed += 1
    return processed


def create_reconciliation_run(
    session: Session,
    statement: StatementVersion,
    *,
    actor_type: str,
    actor_id: str,
    now: datetime,
    grace_seconds: int = 300,
    correlation_id: str,
) -> tuple[ReconciliationRun, bool]:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:statement, 0))"),
        {"statement": statement.id},
    )
    external, application, app_opening = _comparison_inputs(session, statement)
    grace_allowed = now < statement.period_end + timedelta(seconds=grace_seconds)
    fingerprint = _input_fingerprint(statement, external, application, app_opening, grace_allowed)
    existing = session.scalar(
        select(ReconciliationRun)
        .where(
            ReconciliationRun.statement_version_id == statement.id,
            ReconciliationRun.input_fingerprint == fingerprint,
            ReconciliationRun.grace_pending_allowed.is_(grace_allowed),
            ReconciliationRun.status != "failed",
        )
        .order_by(ReconciliationRun.created_at.desc(), ReconciliationRun.id.desc())
        .limit(1)
    )
    if existing is not None:
        statement.latest_run_id = existing.id
        return existing, True
    if statement.superseded_by is not None:
        raise ValueError("statement_superseded")
    run = ReconciliationRun(
        id=new_id("run"),
        organisation_id=statement.organisation_id,
        merchant_id=statement.merchant_id,
        statement_version_id=statement.id,
        status="queued",
        created_by_type=actor_type,
        created_by_id=actor_id,
        cutoff_at=statement.period_end,
        grace_seconds=grace_seconds,
        input_fingerprint=fingerprint,
        grace_pending_allowed=grace_allowed,
        counts={reason: 0 for reason in REASONS},
        created_at=now,
    )
    session.add(run)
    session.flush()
    statement.latest_run_id = run.id
    session.add(
        AuditEvent(
            id=new_id("aud"),
            organisation_id=statement.organisation_id,
            merchant_id=statement.merchant_id,
            actor_type=actor_type,
            actor_id=actor_id,
            action="reconciliation.queued",
            reason="statement_version_imported",
            object_type="reconciliation_run",
            object_id=run.id,
            correlation_id=correlation_id,
            details={"statement_id": statement.id, "revision": statement.revision},
        )
    )
    return run, False


def _application_movements(
    session: Session, statement: StatementVersion
) -> tuple[list[dict[str, Any]], int]:
    """Read clearing postings independently of processor statement rows."""
    signed_amount = func.sum(
        case((Posting.side == "debit", Posting.amount_minor), else_=-Posting.amount_minor)
    )
    effective_at = func.coalesce(Operation.provider_effective_at, Journal.created_at)
    rows = (
        session.execute(
            select(
                Journal.id.label("journal_id"),
                Journal.event_reference.label("operation_reference"),
                Operation.kind.label("kind"),
                Journal.currency.label("currency"),
                signed_amount.label("amount_minor"),
                effective_at.label("effective_at"),
            )
            .join(Posting, Posting.journal_id == Journal.id)
            .join(Account, Account.id == Posting.account_id)
            .join(Operation, Operation.id == Journal.operation_id)
            .where(
                Journal.merchant_id == statement.merchant_id,
                Journal.currency == statement.currency,
                Account.code == "provider_clearing",
                effective_at < statement.period_end,
            )
            .group_by(
                Journal.id, Journal.event_reference, Operation.kind, Journal.currency, effective_at
            )
            .order_by(effective_at, Journal.event_reference, Journal.id)
        )
        .mappings()
        .all()
    )
    movements = [dict(row) for row in rows]
    app_opening = sum(
        int(row["amount_minor"])
        for row in movements
        if row["effective_at"] < statement.period_start
    )
    return [row for row in movements if row["effective_at"] >= statement.period_start], app_opening


def _comparison_inputs(
    session: Session, statement: StatementVersion
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Read each independently persisted side once; callers must not query per line."""
    external_rows = (
        session.execute(
            select(
                StatementLine.id.label("statement_line_id"),
                StatementLine.line_id,
                StatementLine.row_number,
                StatementLine.operation_reference,
                StatementLine.kind,
                StatementLine.currency,
                StatementLine.amount_minor,
                StatementLine.effective_at,
            )
            .where(StatementLine.statement_version_id == statement.id)
            .order_by(StatementLine.row_number, StatementLine.id)
        )
        .mappings()
        .all()
    )
    external = [dict(row) for row in external_rows]
    application, app_opening = _application_movements(session, statement)
    return external, application, app_opening


def _input_fingerprint(
    statement: StatementVersion,
    external: list[dict[str, Any]],
    application: list[dict[str, Any]],
    app_opening: int,
    grace_allowed: bool,
) -> str:
    def canonical_row(row: dict[str, Any], fields: tuple[str, ...]) -> list[Any]:
        result = []
        for field in fields:
            value = row[field]
            if isinstance(value, datetime):
                value = value.isoformat()
            elif isinstance(value, Decimal):
                value = int(value)
            result.append(value)
        return result

    payload = {
        "statement": [
            statement.id,
            statement.opening_balance_minor,
            statement.closing_balance_minor,
            statement.currency,
            statement.period_start.isoformat(),
            statement.period_end.isoformat(),
        ],
        "application_opening": app_opening,
        "grace_pending_allowed": grace_allowed,
        "external": [
            canonical_row(
                row,
                (
                    "statement_line_id",
                    "line_id",
                    "row_number",
                    "operation_reference",
                    "kind",
                    "currency",
                    "amount_minor",
                    "effective_at",
                ),
            )
            for row in external
        ],
        "application": [
            canonical_row(
                row,
                (
                    "journal_id",
                    "operation_reference",
                    "kind",
                    "currency",
                    "amount_minor",
                    "effective_at",
                ),
            )
            for row in application
        ],
    }
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _build_matches(
    external: list[dict[str, Any]],
    application: list[dict[str, Any]],
    *,
    merchant_id: str,
    grace_allowed: bool,
) -> list[dict[str, Any]]:
    external_by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    application_by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    external_keys: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    application_keys: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    for row in external:
        key = (row["operation_reference"], row["kind"], row["currency"])
        external_by_key[key].append(row)
        external_keys[row["operation_reference"]].add(key)
    for row in application:
        key = (row["operation_reference"], row["kind"], row["currency"])
        application_by_key[key].append(row)
        application_keys[row["operation_reference"]].add(key)

    items: list[dict[str, Any]] = []
    for reference, kind, currency in sorted(set(external_by_key) | set(application_by_key)):
        key = (reference, kind, currency)
        providers = external_by_key.get(key, [])
        ledgers = application_by_key.get(key, [])
        duplicate = len(providers) > 1 or len(ledgers) > 1
        if duplicate:
            for index in range(max(len(providers), len(ledgers))):
                provider = providers[index] if index < len(providers) else None
                ledger = ledgers[index] if index < len(ledgers) else None
                provider_amount = int(provider["amount_minor"]) if provider else None
                application_amount = int(ledger["amount_minor"]) if ledger else None
                provider_line_id = provider["line_id"] if provider else "-"
                ledger_journal_id = ledger["journal_id"] if ledger else "-"
                items.append(
                    {
                        "match_key": f"d:{provider_line_id}:{ledger_journal_id}",
                        "merchant_id": merchant_id,
                        "operation_reference": reference,
                        "kind": kind,
                        "currency": currency,
                        "provider_amount_minor": provider_amount,
                        "application_amount_minor": application_amount,
                        "difference_minor": (provider_amount or 0) - (application_amount or 0),
                        "reason": "duplicate",
                        "statement_line_id": provider["statement_line_id"] if provider else None,
                        "line_id": provider["line_id"] if provider else None,
                        "journal_id": ledger["journal_id"] if ledger else None,
                        "material": True,
                        "exception_id": None,
                    }
                )
            continue

        identity_conflict = bool(
            providers and application_keys.get(reference) and key not in application_keys[reference]
        ) or bool(ledgers and external_keys.get(reference) and key not in external_keys[reference])
        provider = providers[0] if providers else None
        ledger = ledgers[0] if ledgers else None
        if provider is not None and ledger is not None:
            provider_amount = int(provider["amount_minor"])
            application_amount = int(ledger["amount_minor"])
            reason = "amount_mismatch" if provider_amount != application_amount else "exact"
        else:
            provider_amount = int(provider["amount_minor"]) if provider else None
            application_amount = int(ledger["amount_minor"]) if ledger else None
            reason = (
                "conflicting_identity"
                if identity_conflict
                else "timing_pending"
                if grace_allowed
                else "missing_locally"
                if provider is not None
                else "missing_at_provider"
            )
        items.append(
            {
                "match_key": f"b:{reference}:{kind}:{currency}",
                "merchant_id": merchant_id,
                "operation_reference": reference,
                "kind": kind,
                "currency": currency,
                "provider_amount_minor": provider_amount,
                "application_amount_minor": application_amount,
                "difference_minor": (provider_amount or 0) - (application_amount or 0),
                "reason": reason,
                "statement_line_id": provider["statement_line_id"] if provider else None,
                "line_id": provider["line_id"] if provider else None,
                "journal_id": ledger["journal_id"] if ledger else None,
                "material": reason != "exact" and reason != "timing_pending",
                "exception_id": None,
            }
        )
    return items


def process_reconciliation_run(
    factory,
    run_id: str,
    *,
    now: datetime | None = None,
) -> bool:
    """Compute and finish one immutable run from two set-based source reads."""
    current = now or datetime.now(UTC)
    with factory.begin() as session:
        run = session.scalar(
            select(ReconciliationRun)
            .where(ReconciliationRun.id == run_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if run is None or run.status in FINISHED_STATUSES:
            return False
        if run.status == "running" and run.lease_until is not None and run.lease_until > current:
            return False
        run.status = "running"
        run.lease_until = current + timedelta(seconds=120)
        statement = session.get(StatementVersion, run.statement_version_id)
        if statement is None:
            run.status = "failed"
            run.lease_until = None
            run.completed_at = current
            return True
        statement_id = statement.id
        merchant_id = statement.merchant_id
        grace_seconds = run.grace_seconds

    with factory() as session:
        statement = session.get(StatementVersion, statement_id)
        if statement is None:
            return False
        external, application, app_opening = _comparison_inputs(session, statement)
        provider_opening = statement.opening_balance_minor
        provider_closing = statement.closing_balance_minor
        period_end = statement.period_end
        grace_allowed = current < period_end + timedelta(seconds=grace_seconds)
        fingerprint = _input_fingerprint(
            statement, external, application, app_opening, grace_allowed
        )

    items = _build_matches(
        external, application, merchant_id=merchant_id, grace_allowed=grace_allowed
    )
    counts: Counter[str] = Counter(item["reason"] for item in items)
    unmatched_provider = sum(
        abs(int(item["provider_amount_minor"]))
        for item in items
        if item["reason"] != "exact" and item["provider_amount_minor"] is not None
    )
    unmatched_application = sum(
        abs(int(item["application_amount_minor"]))
        for item in items
        if item["reason"] != "exact" and item["application_amount_minor"] is not None
    )
    application_closing = app_opening + sum(int(row["amount_minor"]) for row in application)
    difference = provider_closing - application_closing
    opening_difference = provider_opening - app_opening
    due_at = period_end + timedelta(seconds=grace_seconds)
    has_timing_pending = counts["timing_pending"] > 0

    with factory.begin() as session:
        _lock_merchant_exceptions(session, merchant_id)
        run = session.scalar(
            select(ReconciliationRun)
            .where(ReconciliationRun.id == run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if run is None or run.status != "running":
            return False
        run.input_fingerprint = fingerprint
        run.grace_pending_allowed = grace_allowed
        statement = session.get(StatementVersion, run.statement_version_id)
        if statement is None:
            return False

        unresolved = session.scalars(
            select(ReconciliationException).where(
                ReconciliationException.merchant_id == merchant_id,
                ReconciliationException.status.in_(("open", "investigating")),
                ReconciliationException.material.is_(True),
            )
        ).all()
        unresolved_by_key = {(row.operation_reference, row.kind): row for row in unresolved}
        match_rows: list[dict[str, Any]] = []
        new_exceptions: list[ReconciliationException] = []
        seen_exception_ids: set[str] = set()
        repeated: list[tuple[ReconciliationException, str]] = []
        reobserved_exception_ids: set[str] = set()
        for item in items:
            if not item["material"]:
                match_rows.append({"id": new_id("mtc"), "run_id": run.id, **item})
                continue
            exception = unresolved_by_key.get((item["operation_reference"], item["kind"]))
            if exception is None:
                exception_id = new_id("exc")
                item["exception_id"] = exception_id
                match_id = new_id("mtc")
                exception = ReconciliationException(
                    id=exception_id,
                    organisation_id=run.organisation_id,
                    merchant_id=merchant_id,
                    run_id=run.id,
                    statement_version_id=run.statement_version_id,
                    match_id=match_id,
                    last_seen_run_id=run.id,
                    operation_reference=item["operation_reference"],
                    kind=item["kind"],
                    reason=item["reason"],
                    material=True,
                    provider_amount_minor=item["provider_amount_minor"],
                    application_amount_minor=item["application_amount_minor"],
                    difference_minor=item["difference_minor"],
                    status="open",
                )
                new_exceptions.append(exception)
                unresolved_by_key[(item["operation_reference"], item["kind"])] = exception
                match_rows.append({"id": match_id, "run_id": run.id, **item})
            else:
                item["exception_id"] = exception.id
                match_rows.append({"id": new_id("mtc"), "run_id": run.id, **item})
                if (
                    exception.last_seen_run_id != run.id
                    and exception.id not in reobserved_exception_ids
                ):
                    repeated.append((exception, run.id))
                    reobserved_exception_ids.add(exception.id)
                exception.last_seen_run_id = run.id
            seen_exception_ids.add(exception.id)

        if opening_difference:
            balance_key = (f"opening_{statement.period_start:%Y%m%dT%H%M%SZ}", "balance")
            balance_exception = unresolved_by_key.get(balance_key)
            if balance_exception is None:
                balance_exception = ReconciliationException(
                    id=new_id("exc"),
                    organisation_id=run.organisation_id,
                    merchant_id=merchant_id,
                    run_id=run.id,
                    statement_version_id=run.statement_version_id,
                    match_id=None,
                    last_seen_run_id=run.id,
                    operation_reference=balance_key[0],
                    kind=balance_key[1],
                    reason="amount_mismatch",
                    material=True,
                    provider_amount_minor=provider_opening,
                    application_amount_minor=app_opening,
                    difference_minor=opening_difference,
                    status="open",
                )
                new_exceptions.append(balance_exception)
            else:
                if (
                    balance_exception.last_seen_run_id != run.id
                    and balance_exception.id not in reobserved_exception_ids
                ):
                    repeated.append((balance_exception, run.id))
                    reobserved_exception_ids.add(balance_exception.id)
                balance_exception.last_seen_run_id = run.id
            seen_exception_ids.add(balance_exception.id)

        if match_rows:
            session.execute(insert(ReconciliationMatch), match_rows)
        if new_exceptions:
            session.add_all(new_exceptions)
            for exception in new_exceptions:
                session.add(
                    AuditEvent(
                        id=new_id("aud"),
                        organisation_id=run.organisation_id,
                        merchant_id=merchant_id,
                        actor_type="system",
                        actor_id="reconciliation",
                        action="reconciliation.exception.detected",
                        reason=exception.reason,
                        object_type="reconciliation_exception",
                        object_id=exception.id,
                        correlation_id=new_id("cor"),
                        details={
                            "run_id": run.id,
                            "operation_reference": exception.operation_reference,
                            "kind": exception.kind,
                        },
                    )
                )
        for exception, observed_run_id in repeated:
            session.add(
                ReconciliationExceptionHistory(
                    id=new_id("exh"),
                    exception_id=exception.id,
                    merchant_id=merchant_id,
                    run_id=observed_run_id,
                    actor_type="system",
                    actor_id="reconciliation",
                    action="reobserved",
                    note="The same unresolved issue appeared in another run.",
                    evidence_run_id=None,
                )
            )

        for reason in REASONS:
            counts.setdefault(reason, 0)
        active_count = int(
            session.scalar(
                select(func.count())
                .select_from(ReconciliationException)
                .where(
                    ReconciliationException.id.in_(seen_exception_ids)
                    if seen_exception_ids
                    else text("false"),
                    ReconciliationException.status.in_(("open", "investigating")),
                    ReconciliationException.material.is_(True),
                )
            )
            or 0
        )
        run.counts = dict(counts)
        run.provider_closing_minor = provider_closing
        run.application_closing_minor = application_closing
        run.difference_minor = difference
        run.unmatched_provider_minor = unmatched_provider
        run.unmatched_application_minor = unmatched_application
        run.open_material_exceptions = active_count
        run.next_recheck_at = due_at if has_timing_pending and current < due_at else None
        if active_count:
            run.status = "exceptions"
        elif has_timing_pending:
            run.status = "pending"
        elif difference:
            run.status = "exceptions"
        else:
            run.status = "clean"
        run.lease_until = None
        run.completed_at = current
        session.add(
            AuditEvent(
                id=new_id("aud"),
                organisation_id=run.organisation_id,
                merchant_id=merchant_id,
                actor_type="system",
                actor_id="reconciliation",
                action="reconciliation.completed",
                reason=run.status,
                object_type="reconciliation_run",
                object_id=run.id,
                correlation_id=new_id("cor"),
                details={
                    "difference_minor": run.difference_minor,
                    "open_material_exceptions": run.open_material_exceptions,
                    "counts": dict(counts),
                },
            )
        )
    return True


def _lock_merchant_exceptions(session: Session, merchant_id: str) -> None:
    """Take this before any run or exception row: it orders finishing runs and resolutions."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"reconciliation-exceptions|{merchant_id}"},
    )


def process_due_reconciliation_runs(
    factory, now: datetime | None = None, *, batch_size: int = 25
) -> int:
    current = now or datetime.now(UTC)
    with factory() as session:
        candidates = session.execute(
            select(
                ReconciliationRun.id,
                ReconciliationRun.statement_version_id,
                ReconciliationRun.grace_seconds,
                ReconciliationRun.status,
            )
            .join(StatementVersion, StatementVersion.id == ReconciliationRun.statement_version_id)
            .where(
                or_(
                    ReconciliationRun.status == "queued",
                    # A finished run keeps its recheck time, so only the latest run of a
                    # current statement is due.
                    ReconciliationRun.status.in_(("pending", "exceptions"))
                    & (ReconciliationRun.next_recheck_at <= current)
                    & (StatementVersion.latest_run_id == ReconciliationRun.id)
                    & StatementVersion.superseded_by.is_(None),
                    (ReconciliationRun.status == "running")
                    & or_(
                        ReconciliationRun.lease_until.is_(None),
                        ReconciliationRun.lease_until <= current,
                    ),
                )
            )
            .order_by(ReconciliationRun.created_at, ReconciliationRun.id)
            .limit(batch_size)
        ).all()
    processed = 0
    for run_id, statement_id, grace_seconds, status in candidates:
        target_id = run_id
        try:
            if status in FINISHED_STATUSES:
                with factory.begin() as session:
                    statement = session.get(StatementVersion, statement_id)
                    if statement.superseded_by is not None or statement.latest_run_id != run_id:
                        continue
                    latest, _ = create_reconciliation_run(
                        session,
                        statement,
                        actor_type="system",
                        actor_id="reconciliation-scheduler",
                        now=current,
                        grace_seconds=grace_seconds,
                        correlation_id=new_id("cor"),
                    )
                    target_id = latest.id
            if process_reconciliation_run(factory, target_id, now=current):
                processed += 1
        except Exception:
            # One run that cannot finish must not hold up every other merchant.
            logger.exception("reconciliation_run_failed", extra={"run_id": target_id})
            with factory.begin() as session:
                run = session.scalar(
                    select(ReconciliationRun)
                    .where(ReconciliationRun.id == target_id)
                    .with_for_update()
                )
                if run is not None and run.status in {"queued", "running"}:
                    run.status = "failed"
                    run.lease_until = None
                    run.completed_at = current
    return processed


def proving_runs(
    session: Session, exception_ids: list[str], *, evidence_run_id: str | None = None
) -> dict[str, str]:
    """For each exception, the latest run that proves its problem is gone.

    The run is later than the last run that saw the problem and belongs to a current statement.
    Either the reference and kind match exactly there, or a later revision of the same statement
    that covers the same period no longer mentions them on either side.
    """
    seen, seen_statement = aliased(ReconciliationRun), aliased(StatementVersion)
    same_item = (
        (ReconciliationMatch.run_id == ReconciliationRun.id)
        & (ReconciliationMatch.operation_reference == ReconciliationException.operation_reference)
        & (ReconciliationMatch.kind == ReconciliationException.kind)
    )
    line_differences = (
        select(func.coalesce(func.sum(ReconciliationMatch.difference_minor), 0))
        .where(ReconciliationMatch.run_id == ReconciliationRun.id)
        .correlate(ReconciliationRun)
        .scalar_subquery()
    )
    correlated = (ReconciliationRun, ReconciliationException)
    exact = (
        select(ReconciliationMatch.id)
        .where(same_item, ReconciliationMatch.reason == "exact")
        .correlate(*correlated)
        .exists()
    )
    gone = (
        ~select(ReconciliationMatch.id).where(same_item).correlate(*correlated).exists()
        & (StatementVersion.statement_identifier == seen_statement.statement_identifier)
        & (StatementVersion.period_start <= seen_statement.period_start)
        & (StatementVersion.period_end >= seen_statement.period_end)
        & or_(
            ReconciliationException.kind != "balance",
            # What the lines do not explain is the difference between the opening balances.
            (StatementVersion.period_start == seen_statement.period_start)
            & (ReconciliationRun.difference_minor == line_differences),
        )
    )
    query = (
        select(ReconciliationException.id, ReconciliationRun.id)
        .join(seen, seen.id == ReconciliationException.last_seen_run_id)
        .join(seen_statement, seen_statement.id == seen.statement_version_id)
        .join(
            ReconciliationRun,
            and_(
                ReconciliationRun.merchant_id == ReconciliationException.merchant_id,
                ReconciliationRun.created_at > seen.created_at,
                ReconciliationRun.status.in_(("clean", "pending", "exceptions")),
            ),
        )
        .join(
            StatementVersion,
            and_(
                StatementVersion.id == ReconciliationRun.statement_version_id,
                StatementVersion.superseded_by.is_(None),
            ),
        )
        .where(ReconciliationException.id.in_(exception_ids), or_(exact, gone))
        .ext(distinct_on(ReconciliationException.id))
        .order_by(ReconciliationException.id, ReconciliationRun.created_at.desc())
    )
    if evidence_run_id is not None:
        query = query.where(ReconciliationRun.id == evidence_run_id)
    return {row[0]: row[1] for row in session.execute(query)}


def exception_assign(
    session: Session,
    exception: ReconciliationException,
    *,
    user_id: str,
    actor_id: str,
    correlation_id: str,
) -> None:
    _lock_merchant_exceptions(session, exception.merchant_id)
    locked = session.scalar(
        select(ReconciliationException)
        .where(ReconciliationException.id == exception.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise LookupError("exception_not_found")
    exception = locked
    membership = session.scalar(
        select(Membership).where(
            Membership.user_id == user_id,
            Membership.merchant_id == exception.merchant_id,
            Membership.revoked_at.is_(None),
        )
    )
    user = session.get(User, user_id)
    if membership is None or user is None or user.disabled_at is not None:
        raise LookupError("assignee_not_found")
    if exception.status == "resolved":
        raise ValueError("exception_already_resolved")
    exception.assigned_to_user_id = user_id
    exception.status = "investigating"
    _exception_event(session, exception, actor_id, "assigned", correlation_id, note=None)


def exception_note(
    session: Session,
    exception: ReconciliationException,
    *,
    actor_id: str,
    text_value: str,
    correlation_id: str,
) -> None:
    _lock_merchant_exceptions(session, exception.merchant_id)
    locked = session.scalar(
        select(ReconciliationException)
        .where(ReconciliationException.id == exception.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise ValueError("exception_not_found")
    exception = locked
    if exception.status == "resolved":
        raise ValueError("exception_already_resolved")
    note = text_value.strip()
    if not note or len(note) > 2000:
        raise ValueError("invalid_note")
    if exception.status == "open":
        exception.status = "investigating"
    _exception_event(session, exception, actor_id, "note_added", correlation_id, note=note)


def exception_resolve(
    session: Session,
    exception: ReconciliationException,
    *,
    reviewer_id: str,
    reason: str,
    evidence_run_id: str,
    correlation_id: str,
) -> None:
    _lock_merchant_exceptions(session, exception.merchant_id)
    locked = session.scalar(
        select(ReconciliationException)
        .where(ReconciliationException.id == exception.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None:
        raise ValueError("exception_not_found")
    exception = locked
    if exception.status == "resolved":
        raise ValueError("exception_already_resolved")
    why = reason.strip()
    if not why or len(why) > 500:
        raise ValueError("invalid_resolution_reason")
    last_seen_run = session.scalar(
        select(ReconciliationRun).where(
            ReconciliationRun.id == exception.last_seen_run_id,
            ReconciliationRun.merchant_id == exception.merchant_id,
        )
    )
    evidence = session.scalar(
        select(ReconciliationRun).where(
            ReconciliationRun.id == evidence_run_id,
            ReconciliationRun.merchant_id == exception.merchant_id,
        )
    )
    if last_seen_run is None or evidence is None or evidence.created_at <= last_seen_run.created_at:
        raise ValueError("later_evidence_required")
    if not proving_runs(session, [exception.id], evidence_run_id=evidence.id):
        raise ValueError("evidence_does_not_prove_match")
    exception.status = "resolved"
    exception.resolved_by_user_id = reviewer_id
    exception.resolved_at = datetime.now(UTC)
    exception.resolution_reason = why
    exception.evidence_run_id = evidence.id
    _exception_event(
        session,
        exception,
        reviewer_id,
        "resolved",
        correlation_id,
        note=why,
        evidence_run_id=evidence.id,
        run_id=evidence.id,
    )
    related_run_ids = set(
        session.scalars(
            select(ReconciliationMatch.run_id).where(
                ReconciliationMatch.exception_id == exception.id,
                ReconciliationMatch.merchant_id == exception.merchant_id,
            )
        ).all()
    )
    related_run_ids.update((exception.run_id, exception.last_seen_run_id))
    for related_run_id in sorted(related_run_ids):
        related_run = session.scalar(
            select(ReconciliationRun)
            .where(ReconciliationRun.id == related_run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if related_run is None:
            continue
        open_count = int(
            session.scalar(
                select(func.count(func.distinct(ReconciliationException.id)))
                .select_from(ReconciliationException)
                .outerjoin(
                    ReconciliationMatch,
                    (ReconciliationMatch.exception_id == ReconciliationException.id)
                    & (ReconciliationMatch.merchant_id == ReconciliationException.merchant_id),
                )
                .where(
                    ReconciliationException.merchant_id == exception.merchant_id,
                    ReconciliationException.material.is_(True),
                    ReconciliationException.status.in_(("open", "investigating")),
                    or_(
                        ReconciliationException.run_id == related_run_id,
                        ReconciliationMatch.run_id == related_run_id,
                    ),
                )
            )
            or 0
        )
        related_run.open_material_exceptions = open_count


def _exception_event(
    session: Session,
    exception: ReconciliationException,
    actor_id: str,
    action: str,
    correlation_id: str,
    *,
    note: str | None,
    evidence_run_id: str | None = None,
    run_id: str | None = None,
) -> None:
    session.add(
        ReconciliationExceptionHistory(
            id=new_id("exh"),
            exception_id=exception.id,
            merchant_id=exception.merchant_id,
            run_id=run_id or exception.last_seen_run_id,
            actor_type="user",
            actor_id=actor_id,
            action=action,
            note=note,
            evidence_run_id=evidence_run_id,
        )
    )
    session.add(
        AuditEvent(
            id=new_id("aud"),
            organisation_id=exception.organisation_id,
            merchant_id=exception.merchant_id,
            actor_type="user",
            actor_id=actor_id,
            action=f"reconciliation.exception.{action}",
            reason=note if action in {"note_added", "resolved"} else None,
            object_type="reconciliation_exception",
            object_id=exception.id,
            correlation_id=correlation_id,
            details={"run_id": exception.run_id, "evidence_run_id": evidence_run_id},
        )
    )
