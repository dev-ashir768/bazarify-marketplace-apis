"""Rating maths and automatic moderation checks. Pure functions, no I/O."""

import re
from dataclasses import dataclass


def bayesian_average(rating_sum: int, count: int, global_mean: float, prior_weight: int) -> float:
    """Confidence-adjusted rating: (C*m + sum) / (C + n).

    One 5-star review shouldn't outrank 200 reviews averaging 4.8. With C=10 and a marketplace
    mean of 4.0, a single 5* product scores ~4.09 while 200 x 4.8 scores ~4.76.
    """
    if count <= 0:
        return 0.0
    return round((prior_weight * global_mean + rating_sum) / (prior_weight + count), 4)


_URL = re.compile(r"(https?://|www\.)\S+|\b[\w.-]+\.(com|net|org|pk|io|co|xyz)\b", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PHONE = re.compile(r"(\+?\d[\d\s-]{8,}\d)")
_REPEAT = re.compile(r"(.)\1{9,}")


@dataclass(frozen=True, slots=True)
class CheckResult:
    flags: list[str]

    @property
    def clean(self) -> bool:
        return not self.flags


def auto_check(title: str | None, body: str, blocked_words: list[str]) -> CheckResult:
    """Heuristics that send a review to a human instead of publishing it immediately."""
    text = f"{title or ''} {body}"
    flags: list[str] = []
    if _URL.search(text):
        flags.append("contains a link")
    if _EMAIL.search(text) or _PHONE.search(text):
        flags.append("contains contact details")
    lowered = text.lower()
    hits = [w for w in blocked_words if w and re.search(rf"\b{re.escape(w.lower())}\b", lowered)]
    if hits:
        flags.append("contains blocked words")
    letters = [c for c in text if c.isalpha()]
    if len(letters) >= 20 and sum(c.isupper() for c in letters) / len(letters) > 0.7:
        flags.append("mostly uppercase")
    if _REPEAT.search(text):
        flags.append("repeated characters")
    return CheckResult(flags)


def display_name(full_name: str | None) -> str:
    """'Ayesha Khan' -> 'Ayesha K.' Never exposes emails."""
    parts = (full_name or "").split()
    if not parts:
        return "Customer"
    return parts[0] if len(parts) == 1 else f"{parts[0]} {parts[-1][0].upper()}."
