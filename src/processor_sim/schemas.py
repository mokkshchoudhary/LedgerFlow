"""Validated HTTP request schemas for the processor simulator."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

REF_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class OperationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: str
    merchant_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    amount_minor: int
    currency: str
    payment_method: str | None = None
    original_reference: str | None = None
    correlation_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")

    @field_validator("amount_minor", mode="before")
    @classmethod
    def validate_amount(cls, value: object) -> int:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1 <= value <= 10_000_000_000
        ):
            raise ValueError("amount_minor must be a positive bounded integer")
        return value

    @model_validator(mode="after")
    def validate_fields(self) -> OperationInput:
        if not REF_RE.fullmatch(self.reference):
            raise ValueError("invalid reference")
        if self.currency != "GBP":
            raise ValueError("only GBP is supported")
        return self


class StatementInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    merchant_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    start: datetime
    end: datetime
    currency: str

    @model_validator(mode="after")
    def valid_interval(self) -> StatementInput:
        if self.start.tzinfo is None or self.end.tzinfo is None or self.end <= self.start:
            raise ValueError("start and end must be timezone-aware and form a non-empty interval")
        if self.currency != "GBP":
            raise ValueError("only GBP is supported")
        return self


class FaultInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    merchant_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    fault: str
    count: int = Field(default=1, ge=1, le=100)
    params: dict[str, Any] = Field(default_factory=dict)
    expires_in_seconds: int = Field(default=600, ge=1, le=3600)

    @model_validator(mode="after")
    def validate_params(self) -> FaultInput:
        schemas = {
            "accept_then_drop_response": set(),
            "delay_response": {"delay_ms"},
            "unavailable": set(),
            "decline": {"kind"},
            "hold_callbacks": set(),
            "lose_callback": set(),
            "duplicate_callback": {"copies"},
            "stale_processing_after_final": set(),
            "callback_bad_signature": set(),
            "callback_amount_mismatch": {"amount_delta_minor"},
            "statement_amount_error": {"kind", "amount_delta_minor"},
        }
        if self.fault not in schemas:
            raise ValueError("unknown fault")
        if set(self.params) - schemas[self.fault]:
            raise ValueError("unknown fault parameter")
        if schemas[self.fault] == set() and self.params:
            raise ValueError("fault takes no parameters")
        if self.fault == "delay_response":
            value = self.params.get("delay_ms", 0)
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 30_000:
                raise ValueError("delay_ms must be an integer from 0 to 30000")
        if self.fault == "duplicate_callback":
            value = self.params.get("copies", 2)
            if isinstance(value, bool) or not isinstance(value, int) or not 2 <= value <= 5:
                raise ValueError("copies must be an integer from 2 to 5")
        if self.fault == "callback_amount_mismatch":
            value = self.params.get("amount_delta_minor", 1)
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not -10_000_000_000 <= value <= 10_000_000_000
            ):
                raise ValueError("amount_delta_minor must be a bounded integer")
        if self.fault == "statement_amount_error":
            if self.params.get("kind") not in {"capture", "refund", "payout"}:
                raise ValueError("statement fault kind must be a supported operation kind")
            value = self.params.get("amount_delta_minor", 0)
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not -10_000_000_000 <= value <= 10_000_000_000
            ):
                raise ValueError("amount_delta_minor must be a bounded integer")
        if self.fault == "decline" and self.params.get("kind") not in {
            "capture",
            "refund",
            "payout",
        }:
            raise ValueError("decline fault kind must be a supported operation kind")
        return self


class ReleaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    merchant_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
