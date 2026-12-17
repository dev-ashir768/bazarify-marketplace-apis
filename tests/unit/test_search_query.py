from decimal import Decimal

import pytest

from app.modules.search.query import MAX_WINDOW, SearchParams, build_search, build_suggest


def _filters(body: dict) -> list[dict]:  # type: ignore[type-arg]
    return body["query"]["function_score"]["query"]["bool"]["filter"]  # type: ignore[no-any-return]


def test_text_query_has_typo_tolerance_and_code_lookup() -> None:
    body = build_search(SearchParams(q="GAD-00012"))
    should = body["query"]["function_score"]["query"]["bool"]["must"][0]["bool"]["should"]
    assert should[0] == {"term": {"codes": {"value": "gad00012", "boost": 20}}}
    fuzzy = should[1]["multi_match"]
    assert fuzzy["fuzziness"] == "AUTO:5,8" and fuzzy["prefix_length"] == 1
    assert "suggest" in body


def test_no_query_matches_all_without_suggest() -> None:
    body = build_search(SearchParams())
    assert body["query"]["function_score"]["query"]["bool"]["must"] == [{"match_all": {}}]
    assert "suggest" not in body


def test_filters() -> None:
    body = build_search(
        SearchParams(category="electronics/", min_price=Decimal(100), max_price=Decimal(500), in_stock=True)
    )
    f = _filters(body)
    assert {"term": {"category.ancestors": "electronics"}} in f
    assert {"range": {"max_price": {"gte": 100.0}}} in f  # price ranges overlap
    assert {"range": {"min_price": {"lte": 500.0}}} in f
    assert {"term": {"in_stock": True}} in f


def test_attrs_go_to_post_filter_for_multiselect_facets() -> None:
    body = build_search(SearchParams(attrs={"size": ["M", "L"]}))
    post = body["post_filter"]["bool"]["filter"]
    assert post[0]["nested"]["path"] == "attrs"
    assert "attr__size" in body["aggs"] and "brands" not in body["aggs"]


def test_store_names_are_searchable() -> None:
    body = build_search(SearchParams(q="zamzam"))
    assert "store_names^3" in str(body["query"])


@pytest.mark.parametrize(
    ("sort", "first"),
    [("price_asc", {"min_price": {"order": "asc", "missing": "_last"}}), ("newest", {"created_at": "desc"})],
)
def test_sorting(sort: str, first: dict) -> None:  # type: ignore[type-arg]
    assert build_search(SearchParams(sort=sort))["sort"][0] == first  # type: ignore[arg-type]


def test_deep_pagination_rejected() -> None:
    with pytest.raises(ValueError, match="offset"):
        build_search(SearchParams(offset=MAX_WINDOW, limit=10))


def test_suggest_uses_search_as_you_type() -> None:
    body = build_suggest("gadg")
    assert body["query"]["bool"]["should"][0]["multi_match"]["type"] == "bool_prefix"


def test_filler_words_are_dropped_from_text_query() -> None:
    body = build_search(SearchParams(q="bottle for kids"))
    should = body["query"]["function_score"]["query"]["bool"]["must"][0]["bool"]["should"]
    assert should[1]["multi_match"]["query"] == "bottle kids"
    assert "description" not in should[1]["multi_match"]["fields"]
