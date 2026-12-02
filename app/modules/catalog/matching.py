"""Duplicate detection scoring (SRS 6). Pure functions, no I/O.

Signals, strongest first:
  barcode (GTIN/EAN) equal          -> 0.99
  barcode both present but different -> treated as a different product (score capped)
  brand + SKU equal                  -> 0.92
  conflicting variant options        -> 0 (e.g. size M vs size L)
  brand equal + title similarity     -> up to 0.85
  title similarity alone             -> up to 0.60

The caller compares the result with configurable thresholds:
  >= auto threshold   : attach to the existing product automatically
  >= review threshold : create a new product AND a pending match for admin review
  otherwise           : new product
"""

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from app.core.text import normalize_code, slugify


@dataclass(frozen=True, slots=True)
class MatchSubject:
    title: str
    brand: str | None = None
    sku: str | None = None
    barcode: str | None = None
    options: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class MatchScore:
    confidence: float
    reasons: dict[str, Any]


def _tokens(title: str) -> str:
    return " ".join(sorted(set(slugify(title, 300).split("-"))))


def title_similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, _tokens(a), _tokens(b)).ratio()


def _options_conflict(a: dict[str, str], b: dict[str, str]) -> bool:
    shared = {k.lower() for k in a} & {k.lower() for k in b}
    la = {k.lower(): v.strip().lower() for k, v in a.items()}
    lb = {k.lower(): v.strip().lower() for k, v in b.items()}
    return any(la[k] != lb[k] for k in shared)


def score(subject: MatchSubject, candidate: MatchSubject) -> MatchScore:
    reasons: dict[str, Any] = {}

    if _options_conflict(subject.options, candidate.options):
        return MatchScore(0.0, {"options": "conflict"})

    bc_a, bc_b = normalize_code(subject.barcode), normalize_code(candidate.barcode)
    if bc_a and bc_b:
        if bc_a == bc_b:
            return MatchScore(0.99, {"barcode": "equal"})
        reasons["barcode"] = "different"

    brand_a = slugify(subject.brand) if subject.brand else None
    brand_b = slugify(candidate.brand) if candidate.brand else None
    same_brand = bool(brand_a and brand_a == brand_b)
    if brand_a and brand_b:
        reasons["brand"] = "equal" if same_brand else "different"

    sku_a, sku_b = normalize_code(subject.sku), normalize_code(candidate.sku)
    if same_brand and sku_a and sku_a == sku_b and "barcode" not in reasons:
        reasons["sku"] = "equal"
        return MatchScore(0.92, reasons)

    sim = title_similarity(subject.title, candidate.title)
    reasons["title_similarity"] = round(sim, 3)
    if same_brand:
        confidence = 0.85 * sim
    elif brand_a and brand_b:
        confidence = 0.3 * sim  # different brands: almost certainly different products
    else:
        confidence = 0.6 * sim
    if reasons.get("barcode") == "different":
        confidence = min(confidence, 0.3)
    return MatchScore(round(confidence, 4), reasons)
