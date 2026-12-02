import jwt
import pytest

from app.core.security import create_token, decode_token, hash_password, verify_password


def test_password_hash_roundtrip() -> None:
    h = hash_password("s3cret-pass")
    assert h != "s3cret-pass"
    assert verify_password("s3cret-pass", h)
    assert not verify_password("wrong", h)


def test_token_type_is_enforced() -> None:
    refresh = create_token("user-1", "refresh")
    assert decode_token(refresh, "refresh")["sub"] == "user-1"
    with pytest.raises(jwt.InvalidTokenError):
        decode_token(refresh, "access")


def test_tampered_token_rejected() -> None:
    token = create_token("user-1", "access") + "x"
    with pytest.raises(jwt.PyJWTError):
        decode_token(token, "access")
