# Bazarify API: Architecture

Related: [TECH_STACK.md](TECH_STACK.md), [CODING_RULES.md](CODING_RULES.md), [API_REFERENCE.md](API_REFERENCE.md), [KNOWLEDGE_BASE.md](KNOWLEDGE_BASE.md).

## 1. System context

Bazarify is a multi-vendor marketplace for Pakistan (PKR, cash on delivery). Vendors are not onboarded by hand: products are synced from provider APIs (today **Orio OMS**)
into our PostgreSQL. Customers are served only from our database and OpenSearch, never live from a provider.

```
Provider APIs (Orio ...)
      | Celery beat (every 5 min)
      v
 sync jobs (queue: sync) --> provider_raw_products
      | normalize
      v
 products / variants / offers        <-- PostgreSQL 16 (source of truth)
      |            |
      |            +--> product_images --> queue "images" --> WebP/AVIF disk cache (+ optional EDSR 2x upscale)
      v
 ranking engine (9 factors) --> OpenSearch 2.17 index (projection, alias bazarify-products)
      v
 FastAPI  --  /api/v1/public/*  --> Website  https://bazarify.app
          --  /api/v1/admin/*   --> Portal   https://portal.bazarify.app   (RBAC)
```

Clients: the **website** (Next.js storefront; browser calls go through a Next rewrite to this API) and the **portal** (Next.js admin; a BFF proxy adds the Bearer token from httpOnly cookies).
The API calls the website's `POST /api/revalidate` (shared `REVALIDATE_SECRET`) to bust cached storefront shelves.

## 2. Processes

| Process | Command | Role |
|---|---|---|
| `api` | `gunicorn app.main:app -k uvicorn.workers.UvicornWorker` (4 workers) | HTTP API |
| `worker-sync` | `celery worker -Q sync,default,search -c 4` | provider sync, catalog, orders, pricing, search indexing |
| `worker-images` | `celery worker -Q images -c 1 --max-memory-per-child` | image fetch, WebP/AVIF, upscaling (one at a time, 2.5 GB cap) |
| `beat` | `celery beat` | schedules |
| `migrate` | `alembic upgrade head` | one-shot before `api` |
| `postgres`, `redis`, `opensearch` | | data stores |
| `backup` | `docker/backup.sh` | periodic DB backup |

## 3. Code layout

```
app/main.py            app factory: middleware (request id, audit, security headers, rate limit), routers, error handlers
app/models.py          registry of every model
app/core/              config, db, security, deps, exceptions, logging, rate_limit, website_cache, crypto
app/api/v1/public|admin|health.py   thin routers
app/modules/<domain>/  models, schemas, repository, service, tasks
app/workers/           celery_app.py (queues, beat), dispatch.py (enqueue after commit)
migrations/versions/   29 Alembic revisions
```

Modules: `providers`, `sources`, `catalog`, `pricing`, `images`, `search`, `ranking`, `recommendations`, `promotions`, `storeorder`, `reviews`, `orders`, `users`, `menus`,
`content`, `tracking`, `analytics`, `notifications`, `audit`, `backups`, `system`.

## 4. Key flows

### 4.1 Provider sync and catalog
1. Beat runs `schedule_due_syncs` every 5 min; due providers get a job (one active job per provider, enforced by a partial unique index).
2. `run_sync_job`: `adapter.iter_products()` pages, hash diff, upsert `provider_raw_products`. A full sync marks unseen products `is_present=false`.
3. `normalize_provider` converts raw items to neutral `NormalizedProduct`, then to `products`, `product_variants`, `product_offers`, writing `price_history` and `inventory_history` only on change.
4. **Matching:** barcode, then brand+SKU, then title similarity (pg_trgm and rapidfuzz). Score >= 0.9 attaches to an existing product; 0.6 to 0.9 creates a product plus a pending match for admin review; never auto-merges below 0.9.
5. Admin edits lock fields so later syncs do not overwrite them. Products a provider removes lose their offers; a product with no active offers becomes inactive.
6. Orio vendors are picked by admins from the vendor directory (`sources`), imported as providers `BZ-V-xxxx`, and resynced every 6 hours.

### 4.2 Images
`product_images` -> `process_image` (queue `images`): secure download (https only, allowlist, public-IP check per redirect, size limits) -> quality grade (`approved`, `low_resolution`, `blurry`, `invalid`, `inaccessible`,
`processing_failed`) -> WebP variants (AVIF on demand) -> content-addressed disk cache with TTL and LRU cleanup. Low-resolution photos may be upscaled 2x (EDSR, CPU, runtime switch `enhance_enabled`).
`GET /media/{image_id}/{variant}` serves from cache, or queues generation and redirects to the provider URL. Near-duplicate photos from several vendors show only the best copy.

### 4.3 Search
- PostgreSQL to OpenSearch projection, updated after normalize, admin edits, match approvals and image changes, plus a nightly full rebuild. Alias swap for reindex (`MAPPING_VERSION = 6`).
- Query: filler words dropped, exact words boosted x8 over fuzzy (`AUTO:5,8`), description exact-only, stemmed analyzer. Text score is multiplied by `1 + in-stock boost + rank_score`.
- `suggest` returns products and phrases mined from titles. If OpenSearch is down, search falls back to PostgreSQL (`degraded: true`).

### 4.4 Ranking, promotions, store order
- Score = weighted mean (0..1) of rating, review confidence, popularity, sales, price competitiveness, availability, image quality, engagement, freshness. Rules per category; hourly recompute; optional learned model.
- **Promotions:** Light/Medium/Strong (weights 2/5/12) as `function_score` filters on stores, categories, keywords or hand-picked products; cached 30 s; optional home shelf.
- **Store order:** admin-chosen leading stores; each round shows 3 products from each in order, then 3 from all others. Applies to home and category browse (not text search, a single-store view or non-relevance/popularity sorts).
  A 600-item window is reordered in Python (`storeorder/mix.py`); featured products lead inside their store.
- Browse without `q` and `sort=popularity` is switched to `relevance` while a boost is live.

### 4.5 Orders (COD)
Checkout creates one `order` and one `vendor_order` per provider, with `order_status_events`. Dispatch to the vendor is behind `ORIO_ORDERS_ENABLED`. Vendor statuses sync every 5 min.
`OrderStatus`: placed, processing, partially_shipped, shipped, partially_delivered, delivered, cancelled, action_required. `PaymentStatus`: cod_pending, cod_collected, not_collected.
Emails go through an outbox table sent by a 20-second task.

### 4.6 Auth and access
JWT HS256, access 15 min, refresh 30 days (rotating, hashed in `refresh_tokens`), argon2 passwords, Google sign-in. Anonymous visitors send `X-Session-Id`.
Staff have roles to permissions; `is_super_admin` bypasses checks. The portal sidebar is a DB menu tree returned by `GET /admin/me`.

### 4.7 Reviews, tracking, recommendations
Reviews are auto-checked (links, blocked words, spam) and may be moderated; ratings use a Bayesian average. Events (views, clicks, carts, wishlists, searches) feed popularity, engagement, trending
and "also viewed". Recommendations: personalised "for you", trending/popular, similar.

## 5. Scheduled work (Celery beat, seconds)

| Task | Every |
|---|---|
| schedule due provider syncs | 300 |
| normalize pending raw products | 600 |
| email outbox | 20 |
| vendor order status sync | 300 |
| product stats, disk check | 900 |
| analytics rollup, ranking recompute | 3600 |
| related recommendations | 21600 |
| image cache cleanup | 6 h |
| data retention, refresh-token prune, vendor directory refresh | daily |
| ranking ML retrain | weekly |

## 6. Cross-cutting

- **Errors:** one JSON shape everywhere (`error.code`, `message`, `request_id`, optional `fields`); `X-Request-ID` on every response.
- **Observability:** structlog (JSON in production), `/health`, task failure and retry signals logged, audit log of staff actions, disk-usage checks that free the image cache when critical.
- **Security:** headers middleware, rate limits (slowapi/Redis), encrypted provider credentials, docs off in production, strong secret enforced.
- **Data safety:** nightly DB backups (`BACKUP_DIR`), review photos on a persistent volume, retention policies via `RETENTION_*_DAYS`.
- **Resource budgets:** Postgres connections: 4 workers x (pool 10 + overflow 10) = 80, plus Celery and backup, under `max_connections=200`.

## 7. Deployment topology (production)

One cPanel/Apache VPS (OpenVZ, no swap). Docker Compose runs the API stack; the container listens on 8000, published on `127.0.0.1:8003`, and Apache proxies `api.bazarify.app`.
Website (PM2, port 3001) and portal (PM2, port 3008) run beside it. Compose `nginx` and `certbot` are not used there.
Deploy: `cd ~/marketplace-apis && git pull origin main && docker compose up -d --build api worker-sync beat` (migrations run first, automatically).

## 8. Design decisions worth remembering

| Decision | Why |
|---|---|
| Serve customers from our DB, not providers | speed, availability, one search index |
| OpenSearch as a projection, PostgreSQL as truth | rebuildable; PG fallback if search is down |
| No manual synonyms, rely on stemming and fuzzy | a synonym list cannot be maintained |
| Ranking multiplies text score, never replaces it | what the customer typed must win |
| Store order mixes 3-at-a-time | no single store fills the first page |
| Images processed one at a time with a memory cap | the upscaler peaked near 1.5 GB and took the host down once |
| Provider code isolated in adapters | new provider needs no core change |
| `openapi.json` committed and CI-checked | frontends generate their types from it |
