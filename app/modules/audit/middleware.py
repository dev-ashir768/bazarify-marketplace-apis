"""Records every admin mutation (POST/PUT/PATCH/DELETE under /admin) — success or failure.

Implemented as pure ASGI middleware so no endpoint can forget to audit. The request body is
captured (up to 16 KB), secrets are redacted, and the row is written in its own session after
the response is sent, so auditing never changes the response. A failure to write is logged loudly.
"""

import json
import re
import uuid
from typing import Any

import jwt
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.logging import get_logger
from app.core.security import decode_token
from app.modules.audit.models import AuditLog
from app.modules.users.models import User

log = get_logger(__name__)

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
MAX_BODY = 16 * 1024
SENSITIVE = re.compile(r"pass(word)?|secret|token|api[_-]?key|authorization|credential|config|private", re.I)
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: "***" if SENSITIVE.search(str(k)) else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value[:100]]
    return value


def _resource(path: str, prefix: str) -> tuple[str | None, str | None]:
    """/api/v1/admin/products/<id>/images/order -> ("products", "<id>")."""
    parts = [p for p in path[len(prefix) :].split("/") if p]
    rtype = parts[0] if parts else None
    rid = next((p for p in parts[1:] if _UUID.match(p)), None)
    return rtype, rid


class AuditMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.prefix = f"{get_settings().api_v1_prefix}/admin"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] not in MUTATING
            or not scope["path"].startswith(self.prefix)
        ):
            await self.app(scope, receive, send)
            return

        body = bytearray()
        status = {"code": 500}

        async def receive_wrapper() -> Message:
            message = await receive()
            if message["type"] == "http.request" and len(body) < MAX_BODY:
                body.extend(message.get("body", b"")[: MAX_BODY - len(body)])
            return message

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        finally:
            await self._write(scope, bytes(body), status["code"])

    async def _write(self, scope: Scope, body: bytes, status_code: int) -> None:
        headers = {k.decode().lower(): v.decode(errors="replace") for k, v in scope.get("headers", [])}
        try:
            actor_id: uuid.UUID | None = None
            auth = headers.get("authorization", "")
            if auth.lower().startswith("bearer "):
                try:
                    actor_id = uuid.UUID(decode_token(auth[7:], "access")["sub"])
                except (jwt.PyJWTError, ValueError, KeyError):
                    actor_id = None
            changes: dict[str, Any] | None = None
            ctype = headers.get("content-type", "")
            if body and "json" in ctype:
                try:
                    parsed = json.loads(body)
                    changes = redact(parsed) if isinstance(parsed, dict) else {"_body": redact(parsed)}
                except ValueError:
                    changes = {"_body": "<invalid json>"}
            elif body:
                changes = {"_body": f"<{ctype.split(';')[0] or 'binary'} {len(body)} bytes>"}
            route = scope.get("route")
            template = getattr(route, "path", None) or scope["path"]
            rtype, rid = _resource(scope["path"], self.prefix)
            client = scope.get("client")
            async with SessionLocal() as s:
                user = await s.get(User, actor_id) if actor_id else None
                s.add(
                    AuditLog(
                        actor_id=user.id if user else None,
                        actor_email=user.email if user else None,
                        action=f"{scope['method']} {template.removeprefix(get_settings().api_v1_prefix)}",
                        resource_type=rtype,
                        resource_id=rid,
                        status_code=status_code,
                        ip=client[0] if client else None,
                        user_agent=headers.get("user-agent", "")[:300] or None,
                        changes=changes,
                    )
                )
                await s.commit()
        except Exception:
            log.exception("audit_write_failed", path=scope.get("path"), status=status_code)
