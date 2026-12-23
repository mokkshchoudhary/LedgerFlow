"""Local password authentication and revocable browser sessions."""

import hashlib
import hmac
import math
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy import case, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ledgerflow.ids import new_id
from ledgerflow.persistence.models import LoginAttempt, Membership, User, UserSession

_hasher = PasswordHasher()
_DUMMY = _hasher.hash("ledgerflow-constant-time-dummy-password")
_WINDOW = timedelta(minutes=15)
_ACCOUNT_LIMIT = 10
_CLIENT_LIMIT = 60


class LoginRateLimited(Exception):
    def __init__(self, retry_after: int):
        self.retry_after = max(1, retry_after)


def password_hash(password: str) -> str:
    return _hasher.hash(password)


def verify_password(encoded: str, password: str) -> bool:
    try:
        return _hasher.verify(encoded, password)
    except VerifyMismatchError:
        return False


@dataclass(frozen=True)
class UserPrincipal:
    user_id: str
    username: str
    memberships: tuple[tuple[str, str], ...]
    session_id: str
    csrf_token: str


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def _increment_bucket(
    factory, account_key: str, client_key: str, now: datetime
) -> tuple[int, datetime]:
    with factory.begin() as write:
        cutoff = now - _WINDOW
        statement = (
            insert(LoginAttempt)
            .values(
                id=new_id("lat"),
                account_key=account_key,
                client_key=client_key,
                attempts=1,
                window_started_at=now,
            )
            .on_conflict_do_update(
                constraint="uq_login_attempt_bucket",
                set_={
                    "attempts": case(
                        (LoginAttempt.window_started_at < cutoff, 1),
                        else_=LoginAttempt.attempts + 1,
                    ),
                    "window_started_at": case(
                        (LoginAttempt.window_started_at < cutoff, now),
                        else_=LoginAttempt.window_started_at,
                    ),
                },
            )
            .returning(LoginAttempt.attempts, LoginAttempt.window_started_at)
        )
        row = write.execute(statement).one()
        return int(row.attempts), row.window_started_at


def _rate_limit(factory, username: str, client_address: str, now: datetime) -> None:
    account = _digest(username.casefold())
    client = _digest(client_address)
    account_attempts, account_started = _increment_bucket(factory, account, "_account_", now)
    client_attempts, client_started = _increment_bucket(factory, "_client_", client, now)
    with factory.begin() as write:
        write.query(LoginAttempt).filter(
            LoginAttempt.window_started_at < now - timedelta(days=1)
        ).delete(synchronize_session=False)
    if account_attempts > _ACCOUNT_LIMIT or client_attempts > _CLIENT_LIMIT:
        remaining = max(
            (account_started + _WINDOW - now).total_seconds(),
            (client_started + _WINDOW - now).total_seconds(),
        )
        raise LoginRateLimited(math.ceil(remaining))


def _reset_account_bucket(factory, username: str, now: datetime) -> None:
    # The client bucket stays: one known password must not allow unlimited guesses elsewhere.
    with factory.begin() as write:
        write.execute(
            update(LoginAttempt)
            .where(
                LoginAttempt.account_key == _digest(username.casefold()),
                LoginAttempt.client_key == "_account_",
            )
            .values(attempts=0, window_started_at=now)
        )


def login(
    session: Session,
    username: str,
    password: str,
    *,
    factory,
    client_address: str,
    now: datetime | None = None,
):
    current = now or datetime.now(UTC)
    _rate_limit(factory, username, client_address, current)
    user = session.scalar(select(User).where(User.username == username))
    encoded = user.password_hash if user is not None else _DUMMY
    valid = verify_password(encoded, password)
    if user is None or not valid or user.disabled_at is not None:
        return None
    _reset_account_bucket(factory, username, current)
    token = secrets.token_urlsafe(32)
    csrf = csrf_token_for_session(token)
    row = UserSession(
        id=new_id("ses"),
        user_id=user.id,
        token_digest=hashlib.sha256(token.encode()).digest(),
        csrf_digest=hashlib.sha256(csrf.encode()).digest(),
        expires_at=current + timedelta(hours=12),
        last_seen_at=current,
    )
    session.add(row)
    memberships = session.scalars(
        select(Membership).where(Membership.user_id == user.id, Membership.revoked_at.is_(None))
    ).all()
    return user, token, csrf, row, memberships


def csrf_token_for_session(token: str) -> str:
    """Derive the browser CSRF token without storing a recoverable token."""
    return hmac.new(token.encode(), b"ledgerflow-csrf-v1", hashlib.sha256).hexdigest()


def authenticate_session(
    session: Session,
    token: str | None,
    *,
    factory=None,
    now: datetime | None = None,
):
    if not token:
        return None
    digest = hashlib.sha256(token.encode()).digest()
    row = session.scalar(
        select(UserSession)
        .where(UserSession.token_digest == digest)
        .execution_options(populate_existing=True)
    )
    current = now or datetime.now(UTC)
    if (
        row is None
        or row.revoked_at
        or row.expires_at <= current
        or row.last_seen_at <= current - timedelta(minutes=30)
    ):
        return None
    user = session.get(User, row.user_id)
    if user is None or user.disabled_at:
        return None
    if factory is not None and row.last_seen_at <= current - timedelta(minutes=1):
        with factory.begin() as touch:
            touch.execute(
                update(UserSession)
                .where(
                    UserSession.id == row.id,
                    UserSession.revoked_at.is_(None),
                    UserSession.expires_at > current,
                    UserSession.last_seen_at <= current - timedelta(minutes=1),
                )
                .values(last_seen_at=current)
            )
        row.last_seen_at = current
    memberships = session.scalars(
        select(Membership).where(Membership.user_id == user.id, Membership.revoked_at.is_(None))
    ).all()
    return user, row, memberships


def check_csrf(row: UserSession, value: str | None) -> bool:
    return value is not None and hmac.compare_digest(
        row.csrf_digest, hashlib.sha256(value.encode()).digest()
    )
