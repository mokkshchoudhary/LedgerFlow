"""Independent provider records. Posted operation and statement facts are append-only."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def new_id(prefix: str) -> str:
    from uuid import uuid4

    return f"{prefix}_{uuid4().hex}"


class Operation(Base):
    __tablename__ = "operations"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("po"))
    reference: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    payment_method: Mapped[str | None] = mapped_column(String(32))
    original_reference: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    failure_code: Mapped[str | None] = mapped_column(String(40))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    attempts: Mapped[list["OperationAttempt"]] = relationship(back_populates="operation")
    callbacks: Mapped[list["CallbackEvent"]] = relationship(back_populates="operation")
    __table_args__ = (CheckConstraint("amount_minor > 0", name="ck_operation_positive_amount"),)


class OperationAttempt(Base):
    __tablename__ = "operation_attempts"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("pat"))
    reference: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    operation_id: Mapped[str | None] = mapped_column(ForeignKey("operations.id"))
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    result: Mapped[str] = mapped_column(String(32), nullable=False)
    operation: Mapped[Operation | None] = relationship(back_populates="attempts")


class CallbackEvent(Base):
    __tablename__ = "callback_events"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("evt"))
    operation_id: Mapped[str] = mapped_column(ForeignKey("operations.id"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(12), nullable=False, default="queued")
    copies: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    amount_delta_minor: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    bad_signature_first: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(40))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=8)
    operation: Mapped[Operation] = relationship(back_populates="callbacks")
    deliveries: Mapped[list["CallbackDelivery"]] = relationship(back_populates="event")


class CallbackDelivery(Base):
    __tablename__ = "callback_deliveries"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("cdl"))
    event_id: Mapped[str] = mapped_column(
        ForeignKey("callback_events.id"), nullable=False, index=True
    )
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    status_code: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    event: Mapped[CallbackEvent] = relationship(back_populates="deliveries")
    __table_args__ = (UniqueConstraint("event_id", "attempt_no"),)


class StatementRevision(Base):
    __tablename__ = "statement_revisions"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("stm"))
    statement_id: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    merchant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    opening_balance_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    closing_balance_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    lines: Mapped[list["StatementLine"]] = relationship(back_populates="revision")
    __table_args__ = (UniqueConstraint("statement_id", "revision"),)


class StatementLine(Base):
    __tablename__ = "statement_lines"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("sln"))
    revision_id: Mapped[str] = mapped_column(
        ForeignKey("statement_revisions.id"), nullable=False, index=True
    )
    line_id: Mapped[str] = mapped_column(String(24), nullable=False)
    operation_reference: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revision: Mapped[StatementRevision] = relationship(back_populates="lines")


class ProviderBalance(Base):
    """A per-merchant lock row; balance itself is always derived from operations."""

    __tablename__ = "provider_balances"

    merchant_id: Mapped[str] = mapped_column(String(64), primary_key=True)


class Fault(Base):
    __tablename__ = "faults"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("flt"))
    merchant_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    fault: Mapped[str] = mapped_column(String(40), nullable=False)
    count_remaining: Mapped[int] = mapped_column(Integer, nullable=False)
    params: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False, default=dict)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
