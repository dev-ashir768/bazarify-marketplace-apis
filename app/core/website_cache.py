"""Best-effort bust of the marketplace-website Next.js Data Cache after catalog mutations.

Call only after the related DB changes are committed. Failures are logged and never raised —
admin requests must not fail because the storefront is down.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable

import httpx

from app.core.config import get_settings
from app.core.logging import get_logger

log = get_logger(__name__)

# Must match marketplace-website/app/api/revalidate/route.ts ALLOWED.
STORES = "stores"
CATALOG = "catalog"
CATEGORIES = "categories"
BANNERS = "banners"
PROMOTIONS = "promotions"
PRODUCT = "product"
REVIEWS = "reviews"


def notify_website_revalidate(tags: Iterable[str]) -> None:
    """POST {FRONTEND_URL}/api/revalidate with the given cache tags (deduped). No-op if unset."""
    settings = get_settings()
    secret = settings.revalidate_secret
    if secret is None:
        return
    unique = list(dict.fromkeys(t for t in tags if t))
    if not unique:
        return
    url = f"{settings.frontend_url.rstrip('/')}/api/revalidate"
    token = secret.get_secret_value()

    def _run() -> None:
        try:
            with httpx.Client(timeout=5.0) as client:
                res = client.post(
                    url,
                    json={"tags": unique},
                    headers={"Authorization": f"Bearer {token}"},
                )
            if res.is_success:
                log.info("website_cache_revalidated", tags=unique, status=res.status_code)
            else:
                log.warning(
                    "website_cache_revalidate_failed",
                    tags=unique,
                    status=res.status_code,
                    body=res.text[:200],
                )
        except httpx.HTTPError as exc:
            log.warning("website_cache_revalidate_error", tags=unique, error=str(exc))

    threading.Thread(target=_run, daemon=True, name="website-revalidate").start()
