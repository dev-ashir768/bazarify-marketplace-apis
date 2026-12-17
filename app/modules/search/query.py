"""Builds OpenSearch request bodies (pure; unit-tested without a cluster).

Relevance for a text query `q`:
  1. exact SKU/barcode match            (boost 20)  e.g. "GAD-00012"
  2. all words match, typo tolerant     (boost 3)   fuzziness AUTO, first letter must match
  3. prefix of the words being typed    (boost 1)   search_as_you_type
  x  in-stock boost, plus rating/popularity once those signals exist (ranking phase)

Facets use the standard multi-select pattern: attribute filters go in `post_filter`,
so each facet's counts ignore its *own* selection (you can still see other brands' counts
after picking one) but respect all other filters.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from app.core.text import normalize_code

SearchSort = Literal["relevance", "price_asc", "price_desc", "newest", "rating", "popularity"]
Diversify = Literal["category"]
MAX_WINDOW = 10_000
PHRASE_POOL = 40
SOURCE_FIELDS = [
    "id", "slug", "title", "category.id", "category.name", "category.slug", "category.path",
    "min_price", "max_price", "currency", "in_stock", "offer_count", "rating", "rating_avg", "review_count",
    "image_url", "image_id", "stores",
]  # fmt: skip


@dataclass(slots=True)
class SearchParams:
    q: str | None = None
    category: str | None = None  # path, includes subcategories
    min_price: Decimal | None = None
    max_price: Decimal | None = None
    in_stock: bool | None = None
    attrs: dict[str, list[str]] = field(default_factory=dict)  # name -> values (OR within, AND across)
    provider_id: str | None = None
    store: str | None = None  # store slug
    sort: SearchSort = "relevance"
    limit: int = 24
    offset: int = 0
    with_facets: bool = True
    # Home Product Wise: round-robin root categories (ignored when category/q/store set).
    diversify: Diversify | None = None
    # Live promotions: (filter, weight) pairs that lift matching products on relevance sorts.
    boosts: list[tuple[dict[str, Any], float]] = field(default_factory=list)
    # Restrict to one promotion's products (home page shelf).
    only: dict[str, Any] | None = None


_STOPWORDS = frozenset(
    "a an and the for of in on at to with by from or is are my your".split()
)  # fmt: skip


def _clean_query(q: str) -> str:
    """Drop filler words ("bottle for kids" -> "bottle kids") so they can't fuzzy-match unrelated products."""
    words = q.split()
    kept = [w for w in words if w.lower().strip(".,!?'\"") not in _STOPWORDS]
    return " ".join(kept) if kept else q


def _text_query(raw: str) -> dict[str, Any]:
    q = _clean_query(raw)
    should: list[dict[str, Any]] = [
        {
            # exact words first: real "bottle" products must outrank typo matches like "battle"
            "multi_match": {
                "query": q,
                "type": "best_fields",
                "fields": ["title^4", "title.shingles^2", "store_names^3", "category.names^2"],
                "operator": "and",
                "boost": 8,
            }
        },
        {
            "multi_match": {
                "query": q,
                "type": "best_fields",
                "fields": [
                    "title^4",
                    "title.shingles^2",
                    "store_names^3",
                    "category.names^2",
                ],
                "operator": "and",
                # short words must match exactly: "kids" must not become "kits"/"kid"
                "fuzziness": "AUTO:5,8",
                "prefix_length": 1,
                "max_expansions": 50,
                "boost": 1,
            }
        },
        {
            "multi_match": {
                "query": q,
                "type": "bool_prefix",
                "fields": ["title.prefix", "title.prefix._2gram", "title.prefix._3gram"],
                "operator": "and",
            }
        },
    ]
    # description is exact-match only; fuzzy matching long free text returns unrelated products
    should.append({"match": {"description": {"query": q, "operator": "and", "boost": 0.5}}})
    if code := normalize_code(raw):
        should.insert(0, {"term": {"codes": {"value": code.lower(), "boost": 20}}})
    return {"bool": {"should": should, "minimum_should_match": 1}}


def _attr_filters(p: SearchParams, skip: str | None = None) -> list[dict[str, Any]]:
    return [
        {
            "nested": {
                "path": "attrs",
                "query": {
                    "bool": {"filter": [{"term": {"attrs.name": name}}, {"terms": {"attrs.value": values}}]}
                },
            }
        }
        for name, values in sorted(p.attrs.items())
        if values and name != skip
    ]


def _base_filters(p: SearchParams) -> list[dict[str, Any]]:
    f: list[dict[str, Any]] = []
    if p.only:
        f.append(p.only)
    if p.category:
        f.append({"term": {"category.ancestors": p.category.strip("/")}})
    # A product's price range [min_price, max_price] must overlap the requested range.
    if p.min_price is not None:
        f.append({"range": {"max_price": {"gte": float(p.min_price)}}})
    if p.max_price is not None:
        f.append({"range": {"min_price": {"lte": float(p.max_price)}}})
    if p.in_stock is not None:
        f.append({"term": {"in_stock": p.in_stock}})
    if p.provider_id:
        f.append({"term": {"provider_ids": p.provider_id}})
    if p.store:
        f.append({"term": {"stores": p.store}})
    return f


def _sort(p: SearchParams) -> list[Any]:
    tie = {"id": "asc"}
    options: dict[str, list[Any]] = {
        "relevance": ["_score", {"created_at": "desc"}, tie],
        "price_asc": [{"min_price": {"order": "asc", "missing": "_last"}}, tie],
        "price_desc": [{"min_price": {"order": "desc", "missing": "_last"}}, tie],
        "newest": [{"created_at": "desc"}, tie],
        "rating": [{"rating": "desc"}, {"review_count": "desc"}, tie],
        "popularity": [{"popularity": "desc"}, tie],
    }
    return options[p.sort]


def _facets(p: SearchParams) -> dict[str, Any]:
    attr_f = _attr_filters(p)
    both = {"bool": {"filter": attr_f}}
    aggs: dict[str, Any] = {
        "categories": {
            "filter": both,
            "aggs": {"values": {"terms": {"field": "category.ancestors", "size": 100}}},
        },
        "price": {
            "filter": both,
            "aggs": {"min": {"min": {"field": "min_price"}}, "max": {"max": {"field": "max_price"}}},
        },
        "in_stock": {"filter": {"bool": {"filter": [*attr_f, {"term": {"in_stock": True}}]}}},
    }
    # Attribute counts: each attribute ignores its own selection.
    attr_names = sorted(p.attrs) or []
    aggs["attrs"] = {
        "filter": {"match_all": {}},
        "aggs": {
            "nested": {
                "nested": {"path": "attrs"},
                "aggs": {
                    "names": {
                        "terms": {"field": "attrs.name", "size": 30},
                        "aggs": {"values": {"terms": {"field": "attrs.value", "size": 50}}},
                    }
                },
            }
        },
    }
    for name in attr_names:  # precise counts for selected attributes (exclude own selection)
        aggs[f"attr__{name}"] = {
            "filter": {"bool": {"filter": _attr_filters(p, skip=name)}},
            "aggs": {
                "nested": {
                    "nested": {"path": "attrs"},
                    "aggs": {
                        "only": {
                            "filter": {"term": {"attrs.name": name}},
                            "aggs": {"values": {"terms": {"field": "attrs.value", "size": 50}}},
                        }
                    },
                }
            },
        }
    return aggs


def build_search(p: SearchParams) -> dict[str, Any]:
    if p.offset + p.limit > MAX_WINDOW:
        raise ValueError(f"offset + limit must be <= {MAX_WINDOW}")
    query: dict[str, Any] = {
        "bool": {
            "must": [_text_query(p.q)] if p.q else [{"match_all": {}}],
            "filter": _base_filters(p),
        }
    }
    body: dict[str, Any] = {
        "from": p.offset,
        "size": p.limit,
        "track_total_hits": True,
        "_source": SOURCE_FIELDS,
        "query": {
            "function_score": {
                "query": query,
                # multiplier = 1 + 1.5 (in stock) + 2 * rank_score: ranking re-orders results
                # with similar text relevance but never outweighs a much better text match.
                "functions": [
                    {"weight": 1},
                    {"filter": {"term": {"in_stock": True}}, "weight": 1.5},
                    *({"filter": f, "weight": w} for f, w in (p.boosts if p.sort == "relevance" else [])),
                    {
                        "field_value_factor": {
                            "field": "rank_score",
                            "modifier": "none",
                            "missing": 0,
                            "factor": 2,
                        }
                    },
                ],
                "score_mode": "sum",
                "boost_mode": "multiply",
            }
        },
        "sort": _sort(p),
    }
    post = _attr_filters(p)
    if post:
        body["post_filter"] = {"bool": {"filter": post}}
    if p.with_facets:
        body["aggs"] = _facets(p)
    if p.q:
        body["suggest"] = {
            "did_you_mean": {
                "text": p.q,
                "phrase": {
                    "field": "title.shingles",
                    "size": 1,
                    "gram_size": 3,
                    "direct_generator": [{"field": "title.shingles", "suggest_mode": "always"}],
                    "collate": {"query": {"source": {"match": {"title": "{{suggestion}}"}}}, "prune": True},
                },
            }
        }
    return body


def build_suggest(prefix: str, size: int = 8) -> dict[str, Any]:
    return {
        "size": max(size, PHRASE_POOL),  # extra titles are mined for phrase completions
        "_source": ["id", "slug", "title", "image_url"],
        "query": {
            "bool": {
                "should": [
                    {
                        "multi_match": {
                            "query": prefix,
                            "type": "bool_prefix",
                            "fields": ["title.prefix", "title.prefix._2gram", "title.prefix._3gram"],
                        }
                    },
                    {"match": {"title": {"query": prefix, "fuzziness": "AUTO", "prefix_length": 1}}},
                ],
                "minimum_should_match": 1,
            }
        },
        "aggs": {
            "stores": {
                "filter": {"match_phrase_prefix": {"store_names": prefix}},
                "aggs": {"values": {"terms": {"field": "store_names.raw", "size": 3}}},
            },
            "categories": {
                "filter": {"match_phrase_prefix": {"category.names": prefix}},
                "aggs": {"values": {"terms": {"field": "category.path", "size": 3}}},
            },
        },
    }
