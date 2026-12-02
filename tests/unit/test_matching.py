from decimal import Decimal

from app.core.text import normalize_code, slugify
from app.modules.catalog.matching import MatchSubject, score
from app.modules.providers.normalized import NormalizedVariant, StockStatus


def test_barcode_equal_is_near_certain() -> None:
    a = MatchSubject(title="Anything", barcode="8-99000-000001")
    b = MatchSubject(title="Completely different", barcode="899000000001")
    assert score(a, b).confidence == 0.99


def test_different_barcodes_never_auto_merge() -> None:
    a = MatchSubject(title="Audionic Max 5", brand="Audionic", sku="AM5", barcode="111")
    b = MatchSubject(title="Audionic Max 5", brand="Audionic", sku="AM5", barcode="222")
    assert score(a, b).confidence <= 0.3


def test_brand_and_sku_equal() -> None:
    a = MatchSubject(title="X", brand="Ronin", sku="r-100")
    b = MatchSubject(title="Y", brand="RONIN", sku="R100")
    assert score(a, b).confidence == 0.92


def test_conflicting_options_are_different_variants() -> None:
    a = MatchSubject(title="Tee", barcode="1", options={"Size": "M"})
    b = MatchSubject(title="Tee", barcode="1", options={"size": "L"})
    assert score(a, b).confidence == 0


def test_similar_title_same_brand_lands_in_review_band() -> None:
    a = MatchSubject(title="Audionic Airbud 550 Wireless Earbuds", brand="Audionic")
    b = MatchSubject(title="Audionic Airbud 550 Earbuds Wireless (Black)", brand="Audionic")
    c = score(a, b).confidence
    assert 0.6 <= c < 0.9


def test_different_brands_score_low() -> None:
    a = MatchSubject(title="Smart Watch Series 5", brand="Zero")
    b = MatchSubject(title="Smart Watch Series 5", brand="Ronin")
    assert score(a, b).confidence < 0.6


def test_variant_stock_status_is_derived() -> None:
    assert NormalizedVariant(price=Decimal(1), stock_quantity=3).stock_status == StockStatus.IN_STOCK
    assert NormalizedVariant(stock_quantity=0).stock_status == StockStatus.OUT_OF_STOCK
    assert NormalizedVariant().stock_status == StockStatus.UNKNOWN


def test_text_helpers() -> None:
    assert slugify("Électronique & Audio!") == "electronique-audio"
    assert normalize_code(" ab-12 3 ") == "AB123"
    assert normalize_code("") is None
