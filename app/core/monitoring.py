"""Error monitoring (SRS 21). Sentry-compatible (also self-hosted GlitchTip); disabled unless
SENTRY_DSN is set.

Privacy is enforced explicitly in `scrub` (not left to SDK defaults, which change between
versions): no cookies, auth headers, request bodies, query strings or user IPs leave the server.
"""

from typing import Any

import sentry_sdk

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)
SAFE_HEADERS = {"user-agent", "content-type", "accept", "x-request-id"}


def scrub(event: dict[str, Any], _hint: dict[str, Any] | None = None) -> dict[str, Any]:
    request = event.get("request")
    if isinstance(request, dict):
        for key in ("cookies", "data", "query_string", "env"):
            request.pop(key, None)
        headers = request.get("headers")
        if isinstance(headers, dict):
            request["headers"] = {k: v for k, v in headers.items() if k.lower() in SAFE_HEADERS}
    user = event.get("user")
    if isinstance(user, dict):
        event["user"] = {"id": user["id"]} if "id" in user else {}
    return event


def init_monitoring(component: str) -> bool:
    s = get_settings()
    if s.sentry_dsn is None or not s.sentry_dsn.get_secret_value():
        return False
    sentry_sdk.init(
        dsn=s.sentry_dsn.get_secret_value(),
        environment=s.app_env,
        release=s.app_version,
        traces_sample_rate=s.sentry_traces_sample_rate,
        max_request_body_size="never",
        before_send=scrub,  # type: ignore[arg-type]
    )
    sentry_sdk.set_tag("component", component)
    log.info("monitoring_enabled", component=component)
    return True
