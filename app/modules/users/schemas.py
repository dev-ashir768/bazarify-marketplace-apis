import uuid
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.phone import normalize_phone

if TYPE_CHECKING:
    from app.modules.users.models import User


class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    full_name: str | None = Field(default=None, max_length=200)


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class RefreshIn(BaseModel):
    refresh_token: str


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str  # output: stored value as-is (input models validate)
    full_name: str | None
    is_active: bool
    roles: list[str] = []
    phone: str | None = None
    avatar_url: str | None = None
    email_verified: bool = False
    has_password: bool = True  # False for Google sign-ups until they choose one
    providers: list[str] = []  # linked sign-in providers, e.g. ["google"]

    @classmethod
    def from_user(cls, user: "User", providers: list[str] | None = None) -> "UserOut":
        return cls(
            id=user.id,
            email=user.email,
            full_name=user.full_name,
            is_active=user.is_active,
            roles=[r.name for r in user.roles],
            phone=user.phone,
            avatar_url=user.avatar_url,
            email_verified=user.email_verified_at is not None,
            has_password=user.has_password,
            providers=providers or [],
        )


class ProfileUpdateIn(BaseModel):
    full_name: str | None = Field(default=None, max_length=200)
    # "" or null clears it. Sent only when changing it.
    phone: str | None = Field(default=None, max_length=20)

    @field_validator("full_name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        return " ".join(v.split()) if v else v

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str | None) -> str | None:
        return normalize_phone(v) if v and v.strip() else None


class GoogleLoginIn(BaseModel):
    credential: str = Field(min_length=20, max_length=4096)  # the ID token Google's button returns
    # Optional anti-replay value: if the page gave Google a nonce, send it back and we check it.
    nonce: str | None = Field(default=None, min_length=8, max_length=200)


class PasswordChangeIn(BaseModel):
    current_password: str | None = None  # not needed the first time a Google sign-up sets a password
    new_password: str = Field(min_length=8, max_length=128)


class ForgotPasswordIn(BaseModel):
    email: EmailStr


class ResetPasswordIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    new_password: str = Field(min_length=8, max_length=128)


class AddressIn(BaseModel):
    label: str | None = Field(default=None, max_length=40)
    name: str = Field(min_length=2, max_length=120)
    phone: str = Field(min_length=7, max_length=20)
    address_line: str = Field(min_length=5, max_length=300)
    city: str = Field(min_length=2, max_length=80)
    area: str | None = Field(default=None, max_length=120)
    postal_code: str | None = Field(default=None, max_length=12)
    is_default: bool = False

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        return normalize_phone(v)

    @field_validator("label", "name", "address_line", "city", "area")
    @classmethod
    def _squash(cls, v: str | None) -> str | None:
        return " ".join(v.split()) or None if v else v


class AddressUpdateIn(BaseModel):
    """Only the fields sent change. `is_default` can only be turned on (pick another to move it)."""

    label: str | None = Field(default=None, max_length=40)
    name: str | None = Field(default=None, min_length=2, max_length=120)
    phone: str | None = Field(default=None, min_length=7, max_length=20)
    address_line: str | None = Field(default=None, min_length=5, max_length=300)
    city: str | None = Field(default=None, min_length=2, max_length=80)
    area: str | None = Field(default=None, max_length=120)
    postal_code: str | None = Field(default=None, max_length=12)
    is_default: bool | None = None

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str | None) -> str | None:
        return normalize_phone(v) if v else v

    @field_validator("label", "name", "address_line", "city", "area")
    @classmethod
    def _squash(cls, v: str | None) -> str | None:
        return " ".join(v.split()) or None if v else v


class AddressOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    label: str | None
    name: str
    phone: str
    address_line: str
    city: str
    area: str | None
    postal_code: str | None
    is_default: bool
