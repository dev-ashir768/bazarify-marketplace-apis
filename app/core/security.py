"""Password hashing and JWT helpers."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

from app.core.config import get_settings

TokenType = Literal["access", "refresh"]
_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


# Verified against when the email doesn't exist, so "unknown email" and "wrong password"
# take the same time (prevents discovering registered emails by timing).
_DUMMY_HASH = _hasher.hash("timing-equalizer-not-a-real-password")


def burn_password_check(password: str) -> None:
    verify_password(password, _DUMMY_HASH)


def verify_password(password: str, password_hash: str | None) -> bool:
    if password_hash is None:  # Google-only account: no password to match
        return False
    try:
        return _hasher.verify(password_hash, password)
    except VerificationError:
        return False


def create_token(
    subject: str, token_type: TokenType, extra: dict[str, Any] | None = None, *, jti: str | None = None
) -> str:
    s = get_settings()
    now = datetime.now(UTC)
    ttl = (
        timedelta(minutes=s.access_token_expire_minutes)
        if token_type == "access"
        else timedelta(days=s.refresh_token_expire_days)
    )
    payload = {
        "sub": subject,
        "type": token_type,
        "iat": now,
        "exp": now + ttl,
        "jti": jti or uuid.uuid4().hex,
    }
    if extra:
        payload.update(extra)
    return jwt.encode(payload, s.secret_key.get_secret_value(), algorithm=s.jwt_algorithm)


def decode_token(token: str, expected_type: TokenType) -> dict[str, Any]:
    """Raises jwt.PyJWTError on invalid/expired tokens or wrong type."""
    s = get_settings()
    payload: dict[str, Any] = jwt.decode(token, s.secret_key.get_secret_value(), algorithms=[s.jwt_algorithm])
    if payload.get("type") != expected_type:
        raise jwt.InvalidTokenError("wrong token type")
    return payload
