"""Product index definition (SRS 9).

- `title` is analyzed with ASCII folding (e.g. "café" matches "cafe") and has:
    .prefix  search_as_you_type -> autocomplete / suggestions
    .raw     keyword            -> exact sort/aggregation
- `codes` holds normalized SKUs and barcodes for exact lookups ("GAD-00012" == "gad00012").
- `category.ancestors` holds every path prefix, so filtering by "electronics" also matches
  "electronics/audio".
- `attrs` is nested {name, value} so attribute filters and facets stay paired correctly.

The mapping is versioned: change it -> bump MAPPING_VERSION -> run a reindex (alias swap,
zero downtime).
"""

from typing import Any

MAPPING_VERSION = 6  # v2: rating_avg, v3: rank_score, v4: stores, v5: store_names, v6: stemming

INDEX_SETTINGS: dict[str, Any] = {
    "number_of_shards": 1,
    "number_of_replicas": 0,  # single-node VPS; raise when the cluster grows
    "max_result_window": 10_000,
    "analysis": {
        "normalizer": {
            "lower_ascii": {"type": "custom", "filter": ["lowercase", "asciifolding"]},
        },
        "analyzer": {
            "folded": {
                "type": "custom",
                "tokenizer": "standard",
                "filter": ["lowercase", "asciifolding"],
            },
            # Index side: words reduced to their stem ("bottles" -> "bottl").
            "stemmed": {
                "type": "custom",
                "tokenizer": "standard",
                "filter": ["lowercase", "asciifolding", "possessive_en", "light_stem_en"],
            },
            "folded_shingle": {
                "type": "custom",
                "tokenizer": "standard",
                "filter": ["lowercase", "asciifolding", "shingle_2_3"],
            },
        },
        "filter": {
            "shingle_2_3": {"type": "shingle", "min_shingle_size": 2, "max_shingle_size": 3},
            "possessive_en": {"type": "stemmer", "language": "possessive_english"},
            "light_stem_en": {"type": "stemmer", "language": "light_english"},
        },
    },
}

_ref = {
    "properties": {
        "id": {"type": "keyword"},
        "name": {"type": "text", "analyzer": "folded", "fields": {"raw": {"type": "keyword"}}},
        "slug": {"type": "keyword"},
    }
}

MAPPINGS: dict[str, Any] = {
    "dynamic": "strict",
    "_meta": {"mapping_version": MAPPING_VERSION},
    "properties": {
        "id": {"type": "keyword"},
        "slug": {"type": "keyword"},
        "title": {
            "type": "text",
            "analyzer": "stemmed",
            "fields": {
                "prefix": {"type": "search_as_you_type", "analyzer": "folded"},
                "shingles": {"type": "text", "analyzer": "folded_shingle"},  # "did you mean" phrases
                "raw": {"type": "keyword", "normalizer": "lower_ascii", "ignore_above": 300},
            },
        },
        "description": {"type": "text", "analyzer": "stemmed"},
        "category": {
            "properties": {
                **_ref["properties"],
                "path": {"type": "keyword"},
                "ancestors": {"type": "keyword"},
                "names": {"type": "text", "analyzer": "stemmed"},
            }
        },
        "codes": {"type": "keyword", "normalizer": "lower_ascii"},
        "attrs": {
            "type": "nested",
            "properties": {"name": {"type": "keyword"}, "value": {"type": "keyword"}},
        },
        "min_price": {"type": "scaled_float", "scaling_factor": 100},
        "max_price": {"type": "scaled_float", "scaling_factor": 100},
        "currency": {"type": "keyword"},
        "in_stock": {"type": "boolean"},
        "offer_count": {"type": "integer"},
        "provider_ids": {"type": "keyword"},
        "stores": {"type": "keyword"},  # slugs of stores currently selling it
        # Their names: searchable ("zamzam perfume"); a store is the label it sells.
        "store_names": {"type": "text", "analyzer": "folded", "fields": {"raw": {"type": "keyword"}}},
        # Ranking signals; filled by reviews/ranking phases, 0 until then.
        "rating": {"type": "float"},  # confidence-adjusted, for ranking
        "rating_avg": {"type": "float"},  # plain average, for display
        "review_count": {"type": "integer"},
        "popularity": {"type": "float"},
        "rank_score": {"type": "float"},  # rule-based ranking engine, 0..1
        "image_url": {"type": "keyword", "index": False},
        "image_id": {"type": "keyword", "index": False},
        "created_at": {"type": "date"},
        "updated_at": {"type": "date"},
    },
}


def index_body() -> dict[str, Any]:
    return {"settings": INDEX_SETTINGS, "mappings": MAPPINGS}
