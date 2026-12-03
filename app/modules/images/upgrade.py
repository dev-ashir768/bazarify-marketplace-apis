"""Finding a better version of a low-resolution / blurry provider image (SRS 8.4).

Many shops serve resized copies through the URL, and the original is one edit away:

  Shopify         .../shirt_200x200.jpg?v=1      -> .../shirt.jpg?v=1
  WooCommerce/WP  .../shirt-150x150.jpg          -> .../shirt.jpg
  Query resizers  .../shirt.jpg?w=200&h=200      -> .../shirt.jpg  and  ?w=2000&h=2000

Adapters add provider-specific rules via `ProviderAdapter.image_upgrade_candidates`. Every
candidate still goes through the normal secure fetch (domain allowlist, public IP, size limits) and
full validation, and is only used if it is genuinely better (>= 1.5x the pixels, not invalid).
"""

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MAX_CANDIDATES = 3
UPGRADE_DIM = 2000

_SHOPIFY = re.compile(
    r"_(?:\d+x\d*|x\d+|pico|icon|thumb|small|compact|medium|large|grande|original)(?:@\dx)?(?=\.\w{3,4}$)",
    re.I,
)
_WORDPRESS = re.compile(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp)$)", re.I)
_SIZE_PARAMS = {"w", "h", "width", "height", "size", "resize", "fit", "quality", "q", "dpr", "imwidth"}
_DIM_PARAMS = {"w", "h", "width", "height", "imwidth"}


def generic_candidates(url: str) -> list[str]:
    parts = urlsplit(url)
    out: list[str] = []

    path = _SHOPIFY.sub("", parts.path)
    path = _WORDPRESS.sub("", path)
    if path != parts.path:
        out.append(urlunsplit(parts._replace(path=path)))

    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(k.lower() in _SIZE_PARAMS for k, _ in query):
        kept = [(k, v) for k, v in query if k.lower() not in _SIZE_PARAMS]
        out.append(urlunsplit(parts._replace(query=urlencode(kept))))
        bigger = [(k, str(UPGRADE_DIM) if k.lower() in _DIM_PARAMS else v) for k, v in query]
        if bigger != query:
            out.append(urlunsplit(parts._replace(query=urlencode(bigger))))
    return out


def upgrade_candidates(url: str, provider_candidates: list[str]) -> list[str]:
    """Provider rules first (most reliable), then generic ones; deduped, original excluded."""
    seen: dict[str, None] = {}
    for c in [*provider_candidates, *generic_candidates(url)]:
        if c and c != url and c.startswith(("https://", "http://")):
            seen.setdefault(c)
    return list(seen)[:MAX_CANDIDATES]
