import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AuthenticationError, ConflictError, PermissionDeniedError
from app.core.logging import get_logger
from app.core.security import burn_password_check, create_token, decode_token, hash_password, verify_password
from app.modules.notifications.service import queue_email
from app.modules.users.google import GoogleProfile, verify_id_token
from app.modules.users.models import AuthIdentity, PasswordResetToken, RefreshToken, Role, User
from app.modules.users.repository import UserRepository
from app.modules.users.schemas import RegisterIn, TokenPair

log = get_logger(__name__)
DEFAULT_ROLE = "customer"
INVALID_REFRESH = "Invalid refresh token"
STAFF_USE_PASSWORD = "This email belongs to a staff account. Staff sign in with their password on the portal."
RESET_TTL = timedelta(minutes=30)
INVITE_TTL = timedelta(days=7)
ROTATION_GRACE = timedelta(seconds=10)


@dataclass(frozen=True, slots=True)
class ClientInfo:
    ip: str | None = None
    user_agent: str | None = None


class AuthService:
    def __init__(self, repo: UserRepository) -> None:
        self.repo = repo
        self.s = repo.session

    async def register(self, data: RegisterIn) -> User:
        email = data.email.lower()
        if await self.repo.get_by_email(email):
            raise ConflictError("Email already registered")
        user = User(email=email, password_hash=hash_password(data.password), full_name=data.full_name)
        if role := await self.repo.get_role(DEFAULT_ROLE):
            user.roles.append(role)
        return await self.repo.add(user)

    async def login(self, email: str, password: str, client: ClientInfo | None = None) -> TokenPair:
        user = await self.repo.get_by_email(email)
        if user is None or user.password_hash is None:
            burn_password_check(password)  # same timing as a wrong password (Google-only accounts too)
            raise AuthenticationError("Invalid email or password")
        if not verify_password(password, user.password_hash) or not user.is_active:
            raise AuthenticationError("Invalid email or password")
        return await self._issue(user, family_id=uuid.uuid4(), client=client)

    async def login_with_google(
        self, credential: str, nonce: str | None = None, client: ClientInfo | None = None
    ) -> TokenPair:
        """Sign in (or sign up) with a Google ID token. Always a shopper account: staff use their
        password on the portal, and a Google session is never a way into it."""
        profile = await verify_id_token(credential, nonce=nonce)
        identity = await self._google_identity(profile.subject)
        if identity is None:
            try:
                async with self.s.begin_nested():  # a failed insert only undoes this block
                    identity = await self._link_or_create_google(profile)
            except IntegrityError:
                # Two first sign-ins at once (double click): the other request created it.
                identity = await self._google_identity(profile.subject)
                if identity is None:
                    raise ConflictError("Couldn't finish signing in; please try again") from None
        user = await self.repo.get(identity.user_id)
        if user is None or not user.is_active:
            raise AuthenticationError("This account is disabled")
        if user.is_staff:
            raise PermissionDeniedError(STAFF_USE_PASSWORD)
        identity.last_login_at = datetime.now(UTC)
        identity.email = profile.email
        if profile.picture:  # keep it current; a token without one never clears an existing avatar
            user.avatar_url = profile.picture
        return await self._issue(user, family_id=uuid.uuid4(), client=client)

    async def _google_identity(self, subject: str) -> AuthIdentity | None:
        return await self.s.scalar(
            select(AuthIdentity).where(AuthIdentity.provider == "google", AuthIdentity.subject == subject)
        )

    async def _link_or_create_google(self, profile: GoogleProfile) -> AuthIdentity:
        user = await self.repo.get_by_email(profile.email)
        if user is None:
            roles = [r] if (r := await self.repo.get_role(DEFAULT_ROLE)) else []
            user = User(
                email=profile.email,
                password_hash=None,
                full_name=profile.name,
                avatar_url=profile.picture,
                email_verified_at=datetime.now(UTC),
                roles=roles,
            )
            self.s.add(user)
        elif user.is_staff:
            raise PermissionDeniedError(STAFF_USE_PASSWORD)
        elif not user.is_active:
            raise AuthenticationError("This account is disabled")
        else:
            if user.email_verified_at is None:
                # Someone may have registered this address with a password without ever proving they
                # own it (pre-hijacking). Google just proved the real owner: drop that password and
                # every session it opened. The owner can set a new one any time (forgot password).
                user.password_hash = None
                await self.logout_all(user.id)
                user.email_verified_at = datetime.now(UTC)
            if not user.full_name and profile.name:
                user.full_name = profile.name
        await self.s.flush()
        identity = AuthIdentity(
            user_id=user.id, provider="google", subject=profile.subject, email=profile.email
        )
        self.s.add(identity)
        await self.s.flush()
        return identity

    async def refresh(self, refresh_token: str, client: ClientInfo | None = None) -> TokenPair:
        row = await self._row_for(refresh_token, lock=True)
        if row.revoked_at is not None:
            now: datetime = (await self.s.execute(select(func.now()))).scalar_one()
            if row.revoked_reason == "rotated" and now - row.revoked_at < ROTATION_GRACE:
                # Two tabs refreshing at once: not theft. Reject this one, keep the session.
                raise AuthenticationError(INVALID_REFRESH)
            # A rotated/revoked token was presented again: assume theft, kill the whole session.
            await self._revoke_family(row.family_id, "reuse")
            await self.s.commit()  # persist the revocation even though this request fails
            log.warning("refresh_token_reuse", user_id=str(row.user_id), family_id=str(row.family_id))
            raise AuthenticationError(INVALID_REFRESH)
        user = await self.repo.get(row.user_id)
        if not user or not user.is_active:
            raise AuthenticationError(INVALID_REFRESH)
        pair = await self._issue(user, family_id=row.family_id, client=client)
        row.revoked_at = func.now()
        row.revoked_reason = "rotated"
        row.replaced_by = decode_token(pair.refresh_token, "refresh")["jti"]
        await self.s.flush()
        return pair

    async def logout(self, refresh_token: str) -> None:
        """Ends this login session (the token's whole rotation family). Idempotent."""
        try:
            row = await self._row_for(refresh_token, lock=False)
        except AuthenticationError:
            return  # already invalid: nothing to do, and don't reveal anything
        await self._revoke_family(row.family_id, "logout")

    async def change_password(
        self, user: User, current: str | None, new: str, client: ClientInfo | None = None
    ) -> TokenPair:
        """Verify the current password, set the new one, end every other session, and return
        fresh tokens for this device (so the user stays logged in here)."""
        if user.password_hash is not None:  # a Google sign-up choosing a first password has none to check
            if not current or not verify_password(current, user.password_hash):
                raise AuthenticationError("Current password is incorrect")
            if verify_password(new, user.password_hash):
                raise ConflictError("New password must be different from the current one")
        user.password_hash = hash_password(new)
        await self.logout_all(user.id)
        return await self._issue(user, family_id=uuid.uuid4(), client=client)

    async def send_staff_invite(self, user: User, inviter: User) -> None:
        """Email a 7-day link to set the password (portal reset page). Older links stop working."""
        await self.s.execute(
            update(PasswordResetToken)
            .where(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None))
            .values(used_at=func.now())
        )
        token = secrets.token_urlsafe(32)
        self.s.add(
            PasswordResetToken(
                token_hash=_sha256(token), user_id=user.id, expires_at=datetime.now(UTC) + INVITE_TTL
            )
        )
        queue_email(
            self.s,
            user.email,
            "staff_invite",
            {
                "name": (user.full_name or "").split(" ")[0],
                "inviter": inviter.full_name or inviter.email,
                "roles": ", ".join(sorted(r.name for r in user.roles if r.name != "customer")) or "staff",
                "setup_url": f"{get_settings().portal_url.rstrip('/')}/reset-password?token={token}",
                "days": INVITE_TTL.days,
            },
            user_id=user.id,
        )

    async def create_staff(self, email: str, full_name: str | None, roles: list[Role], inviter: User) -> User:
        """New portal user with no usable password; they set one from the invite email."""
        if await self.repo.get_by_email(email):
            raise ConflictError("This email already has an account: give it roles instead")
        user = User(
            email=email.lower(),
            full_name=full_name,
            password_hash=hash_password(secrets.token_urlsafe(32)),  # unknown to anyone
            roles=roles,
        )
        self.s.add(user)
        await self.s.flush()
        await self.send_staff_invite(user, inviter)
        return user

    async def request_password_reset(self, email: str) -> bool:
        """Queue a reset email if the account exists. Callers always answer the same way, so this
        can't be used to find out which emails are registered. Returns True if an email was queued."""
        user = await self.repo.get_by_email(email)
        if user is None or not user.is_active:
            return False
        # Only the newest link works.
        await self.s.execute(
            update(PasswordResetToken)
            .where(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None))
            .values(used_at=func.now())
        )
        token = secrets.token_urlsafe(32)
        self.s.add(
            PasswordResetToken(
                token_hash=_sha256(token), user_id=user.id, expires_at=datetime.now(UTC) + RESET_TTL
            )
        )
        queue_email(
            self.s,
            user.email,
            "password_reset",
            {
                "name": (user.full_name or "").split(" ")[0],
                "reset_url": f"{_reset_base(user).rstrip('/')}/reset-password?token={token}",
                "minutes": int(RESET_TTL.total_seconds() // 60),
            },
            user_id=user.id,
        )
        return True

    async def reset_password(self, token: str, new_password: str) -> None:
        row = await self.s.get(PasswordResetToken, _sha256(token), with_for_update=True)
        if row is None or row.used_at is not None or row.expires_at <= datetime.now(UTC):
            raise AuthenticationError("This reset link is invalid or has expired; request a new one")
        user = await self.repo.get(row.user_id)
        if user is None or not user.is_active:
            raise AuthenticationError("This reset link is invalid or has expired; request a new one")
        row.used_at = func.now()
        user.password_hash = hash_password(new_password)
        if user.email_verified_at is None:  # they just proved they own this inbox
            user.email_verified_at = datetime.now(UTC)
        await self.logout_all(user.id)  # a reset usually means "someone else may have my password"

    async def logout_all(self, user_id: uuid.UUID) -> int:
        result = await self.s.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=func.now(), revoked_reason="logout_all")
        )
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def _row_for(self, token: str, *, lock: bool) -> RefreshToken:
        try:
            payload = decode_token(token, "refresh")
        except jwt.PyJWTError as exc:
            raise AuthenticationError(INVALID_REFRESH) from exc
        row = await self.s.get(RefreshToken, payload.get("jti", ""), with_for_update=lock)
        if row is None or row.user_id != uuid.UUID(payload["sub"]):
            raise AuthenticationError(INVALID_REFRESH)
        return row

    async def _revoke_family(self, family_id: uuid.UUID, reason: str) -> None:
        await self.s.execute(
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=func.now(), revoked_reason=reason)
        )

    async def _issue(self, user: User, *, family_id: uuid.UUID, client: ClientInfo | None) -> TokenPair:
        jti = uuid.uuid4().hex
        sub = str(user.id)
        self.s.add(
            RefreshToken(
                jti=jti,
                user_id=user.id,
                family_id=family_id,
                expires_at=datetime.now(UTC) + timedelta(days=get_settings().refresh_token_expire_days),
                ip=client.ip if client else None,
                user_agent=client.user_agent[:300] if client and client.user_agent else None,
            )
        )
        await self.s.flush()
        return TokenPair(
            access_token=create_token(sub, "access"), refresh_token=create_token(sub, "refresh", jti=jti)
        )


async def prune_refresh_tokens(session: AsyncSession) -> int:
    """Delete tokens expired over a day ago. Revoked tokens are kept until expiry for reuse detection."""
    result = await session.execute(
        delete(RefreshToken).where(RefreshToken.expires_at < func.now() - timedelta(days=1))
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


def _reset_base(user: User) -> str:
    """Staff reset their password on the portal, shoppers on the website."""
    s = get_settings()
    staff = user.is_super_admin or bool(user.permission_codes)
    return s.portal_url if staff else s.frontend_url


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
