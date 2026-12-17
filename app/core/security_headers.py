"""Baseline security headers on every API response.

The API is JSON and images only, so the policy is strict: nothing may load or frame it. HSTS is sent
in production only (a browser that sees it on http://localhost would refuse plain http there).
Headers a proxy already set are left alone.
"""

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_BASE = {
    b"x-content-type-options": b"nosniff",
    b"x-frame-options": b"DENY",
    b"referrer-policy": b"strict-origin-when-cross-origin",
    b"permissions-policy": b"camera=(), microphone=(), geolocation=(), payment=()",
    b"content-security-policy": b"default-src 'none'; frame-ancestors 'none'",
}
_HSTS = (b"strict-transport-security", b"max-age=31536000; includeSubDomains")


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp, *, hsts: bool = False) -> None:
        self.app = app
        self.extra = dict(_BASE)
        if hsts:
            self.extra[_HSTS[0]] = _HSTS[1]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Swagger UI (dev only) loads its assets from a CDN; a 'none' policy would blank it.
        skip_csp = scope["path"].startswith("/docs")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                for k, v in self.extra.items():
                    if k not in present and not (skip_csp and k == b"content-security-policy"):
                        headers.append((k, v))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)
