"""Request id for every request + last-resort JSON 500.

- `X-Request-ID`: taken from the incoming request when it looks safe (nginx can pass its own),
  otherwise generated. Echoed on every response and bound to all log lines of the request.
- Unhandled exceptions become `500 {"error": {"code": "internal_error", ...}}` here, *inside*
  CORS/audit middleware, so browsers still get CORS headers and can read the error. The
  traceback goes to the logs only.
"""

import re
import uuid
from contextvars import ContextVar

import structlog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import get_logger

HEADER = "x-request-id"
_SAFE = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
_current: ContextVar[str | None] = ContextVar("request_id", default=None)
log = get_logger(__name__)


def current_request_id() -> str | None:
    return _current.get()


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = dict(scope["headers"]).get(HEADER.encode(), b"").decode("latin-1")
        rid = incoming if _SAFE.match(incoming) else uuid.uuid4().hex
        _current.set(rid)
        structlog.contextvars.bind_contextvars(request_id=rid)
        started = False

        async def send_with_id(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != HEADER.encode()]
                message["headers"] = [*headers, (HEADER.encode(), rid.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception:
            log.exception("unhandled_error", method=scope.get("method"), path=scope.get("path"))
            if started:
                raise  # response already partly sent; nothing better we can do
            from app.core.exceptions import error_response

            response = error_response(500, "internal_error", "Something went wrong. Please try again.")
            await response(scope, receive, send_with_id)
        finally:
            structlog.contextvars.unbind_contextvars("request_id")
