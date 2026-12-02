import re
import unicodedata

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def slugify(value: str, max_length: int = 150) -> str:
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode().lower()
    return _NON_ALNUM.sub("-", value).strip("-")[:max_length].strip("-") or "item"


def normalize_code(value: str | None) -> str | None:
    """SKU/barcode comparison form: uppercase alphanumerics only."""
    if not value:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9]", "", value).upper()
    return cleaned or None
