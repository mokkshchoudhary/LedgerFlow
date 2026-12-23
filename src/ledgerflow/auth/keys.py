import hashlib
import hmac
import secrets
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledgerflow.persistence.models import ApiKey


@dataclass(frozen=True)
class Principal:
    key_id: str
    merchant_id: str
    organisation_id: str
    scopes: frozenset[str]


def issue_key() -> tuple[str, bytes]:
    raw = "lfk_" + secrets.token_urlsafe(32)
    return raw, hashlib.sha256(raw.encode()).digest()


def authenticate(session: Session, raw: str | None) -> Principal | None:
    candidate = hashlib.sha256((raw or "").encode()).digest()
    rows = session.scalars(select(ApiKey).where(ApiKey.key_digest == candidate)).all()
    if not rows:
        # Constant-time comparison is still performed for a fixed dummy digest.
        hmac.compare_digest(candidate, bytes(32))
        return None
    key = rows[0]
    if not hmac.compare_digest(candidate, key.key_digest) or key.revoked_at is not None:
        return None
    return Principal(key.id, key.merchant_id, key.organisation_id, frozenset(key.scopes))
