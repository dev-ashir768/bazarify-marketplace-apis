# Load test report

**Date:** 2026-12-03 · **Tool:** [`scripts/loadtest.py`](../scripts/loadtest.py) · **Target:** the full
production stack (`docker-compose.yml`): Nginx (HTTPS) -> API (gunicorn, 4 workers) -> PostgreSQL,
Redis, OpenSearch, Celery workers. App rate limits and the Nginx flood guard were opened up for the
test (otherwise the test measures the rate limiter, which correctly answers 429).

**Machine:** a developer laptop (8 CPUs, 7.8 GB RAM for Docker), with the load generator on the same
machine. A VPS with the same CPU count should do at least as well; absolute numbers will differ.

**Catalog:** 500 products, 5 stores, synced through the real provider pipeline.

**Traffic mix per virtual shopper:** search 30%, browse (sorted listing) 15%, product page 25%,
autocomplete 10%, recommendations 10%, cart quote 10%. Anonymous sessions (`X-Session-Id`).

## Result (100 concurrent shoppers, 60 seconds)

| | |
|---|---|
| Requests | 12,941 |
| Throughput | **~215 requests/second** |
| Errors | **0** |

| Endpoint | req/s | p50 ms | p95 ms | p99 ms |
|---|---:|---:|---:|---:|
| search | 61 | 432 | 586 | 703 |
| browse | 30 | 423 | 589 | 684 |
| product page | 67 | 521 | 714 | 1373 |
| recommendations | 19 | 520 | 851 | 1286 |
| autocomplete | 20 | 275 | 386 | 432 |
| cart quote | 18 | 378 | 512 | 611 |

At this load the API's 4 workers are at 100% CPU (the bottleneck); PostgreSQL ~50%, OpenSearch
~90% of one core, 65 database connections in use. Latency above is mostly queueing at full
saturation. With 50 shoppers the same stack served ~90 req/s, limited by the single-process load
generator rather than the server.

**What that means in practice:** one shopper produces roughly one request every few seconds while
browsing, so ~200 req/s is on the order of **1,000+ shoppers browsing at the same time** on 4 cores.

## Problems found and fixed by this test

1. **"Too many clients" under load (5 errors / 12k requests).** 4 workers x (10 + 20 pooled
   connections) could exceed PostgreSQL's default 100 connections. Fixed: PostgreSQL
   `max_connections=200` in compose and per-worker pools `DB_POOL_SIZE=10`, `DB_MAX_OVERFLOW=10`
   (budget documented in `docker-compose.yml`). Re-run: 0 errors.
2. **N+1 queries in product lists.** The database-backed list (also used for recommendations,
   wishlist and recently viewed) ran 121 queries for 24 products. Now 9 (151 ms -> 24 ms).
3. **Pool size trade-off measured.** 5 + 5 per worker: 0 errors but p95 ~1.2-1.5 s (requests
   waiting for a connection). 10 + 10: p95 0.6-0.85 s. Defaults set to 10 + 10.
4. **gunicorn control-server warning** (no home directory for the app user). Fixed in the image.

## Scaling knobs

| Need | Change |
|---|---|
| More API throughput | `WEB_CONCURRENCY` ~= CPU cores (each worker ~1 core at saturation). Keep `WEB_CONCURRENCY x (DB_POOL_SIZE + DB_MAX_OVERFLOW)` well under 200, or raise `max_connections`. |
| Search-heavy traffic | Give OpenSearch more heap/CPU (`OPENSEARCH_JAVA_OPTS`), later a second node. |
| Fewer repeat requests | HTTP caching (CDN or Nginx `proxy_cache`) for product pages and listings, not done yet. |

## How to re-run

```bash
# staging stack with RATE_LIMITS_ENABLED=false, NGINX_RATE_LIMIT=100000r/s, NGINX_BURST=100000
uv run python scripts/loadtest.py --base https://api.bazarify.app/api/v1 --users 25 --seconds 60
# one generator process tops out at ~1 CPU: run several in parallel for more load
```
