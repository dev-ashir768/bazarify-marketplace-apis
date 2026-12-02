"""Symmetric encryption for secrets stored in the DB (provider credentials)."""

import json
from functools import lru_cache
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings


class CredentialsKeyMissingError(RuntimeError):
    pass


@lru_cache
def _fernet() -> Fernet:
    key = get_settings().credentials_encryption_key
    if key is None or not key.get_secret_value():
        raise CredentialsKeyMissingError("CREDENTIALS_ENCRYPTION_KEY is not set")
    return Fernet(key.get_secret_value().encode())


def encrypt_json(data: dict[str, Any]) -> bytes:
    return _fernet().encrypt(json.dumps(data).encode())


def decrypt_json(token: bytes) -> dict[str, Any]:
    try:
        result: dict[str, Any] = json.loads(_fernet().decrypt(token))
    except InvalidToken as exc:
        raise ValueError("Cannot decrypt credentials (wrong CREDENTIALS_ENCRYPTION_KEY?)") from exc
    return result
