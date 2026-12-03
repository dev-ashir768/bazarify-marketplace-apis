"""Builds OpenSearch request bodies (pure; unit-tested without a cluster).

Relevance for a text query `q`:
  1. exact SKU/barcode match            (boost 20)  e.g. "GAD-00012"
  2. all words match, typo tolerant     (boost 3)   fuzziness AUTO, first letter must match
  3. prefix of the words being typed    (boost 1)   search_as_you_type
  x  in-stock boost, plus rating/popularity once those signals exist (ranking phase)

Facets use the standard multi-select pattern: brand and attribute filters go in `post_filter`,
so each facet's counts ignore its *own* selection (you can still see other brands' counts
after picking one) but respect all other filters.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from app.core.text import normalize_code

SearchSort = Literal["relevance", "price_asc", "price_desc", "newest", "rating", "popularity"]
MAX_WINDOW = 10_000
SOURCE_FIELDS = [
    "id", "slug", "title", "brand", "category.id", "category.name", "category.slug", "category.path",
    "min_price", "max_price", "currency", "in_stock", "offer_count", "rating", "rating_avg", "review_count",
    "image_url", "image_id",
]  # fmt: skip


@dataclass(slots=True)
class SearchParams:
    q: str | None = None
    category: str | None = None  # path, includes subcategories
    brands: list[str] = field(default_factory=list)  # slugs, OR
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


def _text_query(q: str) -> dict[str, Any]:
    should: list[dict[str, Any]] = [
        {
            "multi_match": {
                "query": q,
                "type": "best_fields",
                "fields": [
                    "title^4",
                    "title.shingles^2",
                    "brand.name^3",
                    "category.names^2",
                    "description^0.5",
                ],
                "operator": "and",
                "fuzziness": "AUTO",
                "prefix_length": 1,
                "max_expansions": 50,
                "boost": 3,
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
    if code := normalize_code(q):
        should.insert(0, {"term": {"codes": {"value": code.lower(), "boost": 20}}})
    return {"bool": {"should": should, "minimum_should_match": 1}}


def _brand_filter(p: SearchParams) -> list[dict[str, Any]]:
    return [{"terms": {"brand.slug": p.brands}}] if p.brands else []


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
    brand_f, attr_f = _brand_filter(p), _attr_filters(p)
    both = {"bool": {"filter": brand_f + attr_f}}
    aggs: dict[str, Any] = {
        # Brand counts: apply attribute selections, ignore the brand selection.
        "brands": {
            "filter": {"bool": {"filter": attr_f}},
            "aggs": {
                "values": {
                    "terms": {"field": "brand.slug", "size": 50},
                    "aggs": {"name": {"terms": {"field": "brand.name.raw", "size": 1}}},
                }
            },
        },
        "categories": {
            "filter": both,
            "aggs": {"values": {"terms": {"field": "category.ancestors", "size": 100}}},
        },
        "price": {
            "filter": both,
            "aggs": {"min": {"min": {"field": "min_price"}}, "max": {"max": {"field": "max_price"}}},
        },
        "in_stock": {"filter": {"bool": {"filter": [*brand_f, *attr_f, {"term": {"in_stock": True}}]}}},
    }
    # Attribute counts: each attribute ignores its own selection.
    attr_names = sorted(p.attrs) or []
    aggs["attrs"] = {
        "filter": {"bool": {"filter": brand_f}},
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
            "filter": {"bool": {"filter": brand_f + _attr_filters(p, skip=name)}},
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
    post = _brand_filter(p) + _attr_filters(p)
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
        "size": size,
        "_source": ["id", "slug", "title", "brand.name", "image_url"],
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
            "brands": {
                "filter": {"match_phrase_prefix": {"brand.name": prefix}},
                "aggs": {"values": {"terms": {"field": "brand.slug", "size": 3}}},
            },
            "categories": {
                "filter": {"match_phrase_prefix": {"category.names": prefix}},
                "aggs": {"values": {"terms": {"field": "category.path", "size": 3}}},
            },
        },
    }
