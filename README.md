# Bazarify Marketplace API

Multi-provider product aggregation backend. Provider APIs are synced into **our** PostgreSQL by
background workers; the platform serves customers only from our own DB + OpenSearch.

**Stack:** FastAPI · PostgreSQL 16 · SQLAlchemy 2 (async) · Alembic · Celery + Redis · OpenSearch · Pillow · Docker

## Quick start (local)

```bash
cp .env.example .env          # then fill SECRET_KEY / DB creds
make infra                    # postgres, redis, opensearch in docker
make migrate                  # apply DB migrations
make dev                      # http://localhost:8003/docs
```

| Command | What it does |
|---|---|
| `make test` | Pytest (uses a separate `<db>_test` database, recreated each run) |
| `make lint` | Ruff lint + format check + mypy (strict) |
| `make fmt` | Auto-fix lint and format |
| `make migration m="add products"` | Autogenerate a migration |
| `make worker` | Run a Celery worker on all queues |

## Structure

```
app/
  main.py            app factory (middleware, routers, error handlers)
  models.py          registry of all models (for Alembic)
  core/              config, db, security, logging, exceptions, deps
  api/v1/
    public/          customer-facing routers
    admin/           admin routers (RBAC protected)
  modules/<name>/    business logic, one folder per domain
  workers/           Celery app, queues, beat schedule
migrations/          Alembic
tests/unit, tests/integration
docker/              Dockerfile, nginx.conf, dev compose
docker-compose.yml   production stack for the VPS
```

### Module convention (every module follows this)

| File | Responsibility |
|---|---|
| `models.py` | SQLAlchemy tables |
| `schemas.py` | Pydantic request/response models |
| `repository.py` | DB queries only |
| `service.py` | Business logic; raises `AppError` subclasses, never `HTTPException` |
| `tasks.py` | Celery tasks |

Routers are thin: parse input → call service → return schema. They never query the DB directly.

### Rules
- Every new model module must be imported in `app/models.py`.
- Every schema change ships with an Alembic migration.
- Provider-specific code lives only in `modules/providers/adapters/<provider>/`.
- Secrets come from env; never log them (logger redacts known keys).

## Provider sync

```
Celery beat (every 5 min) -> schedule_due_syncs -> creates jobs that are due -> run_sync_job (queue: sync)
Admin: POST /api/v1/admin/providers/{id}/sync -> job -> run_sync_job
run_sync_job: adapter.iter_products() -> per page: hash diff + upsert provider_raw_products -> commit
              full sync: products not seen are marked is_present=false
```

- One active job per provider (enforced by a partial unique index); stuck jobs expire automatically.
- Credentials are Fernet-encrypted (`CREDENTIALS_ENCRYPTION_KEY`) and never returned by the API.
- HTTP client for adapters (`adapters/http.py`): timeouts, retries with jittered exponential backoff, honours `Retry-After` on 429.
- `mock` adapter generates fake products for development.

**Adding a provider:** create `app/modules/providers/adapters/<name>/adapter.py` subclassing `ProviderAdapter`,
decorate with `@register_adapter("<name>")`, import it in `adapters/__init__.py`. No core changes.

### Orio (vendor directory)

Orio OMS hosts ~6,000 vendors (only ~200 have products). Admins pick which ones to sell:

```
POST /admin/sources {code:"orio", name, token}        once; token stored encrypted
POST /admin/sources/{id}/refresh                      vendor directory (also daily by beat)
GET  /admin/sources/{id}/vendors?has_products=true&q= vendors (name/id/store search), most products first
GET  /admin/sources/{id}/vendors/{vid}?live=true      the vendor's stores (fresh counts)
POST /admin/sources/{id}/vendors/{vid}/import {store_ids, delivery_fee, name?}
     -> creates provider "BZ-V-0001" (adapter "orio"; Orio acno in credentials) + first full sync of those stores
PUT  /admin/sources/{id}/vendors/{vid}/stores {store_ids}   change stores (removed stores' products go)
POST /admin/sources/{id}/vendors/{vid}/sync                 sync now
PATCH /admin/sources/{id} {token}                     rotate token (also updates imported vendors)
```

- After import the vendor is a normal provider (resynced every 6 h; stores, catalog, search).
- Mapping (`adapters/orio/adapter.py`): `id` -> product id (SKUs repeat), `price` / `compare_at_price`
  (/`sale_price` when `on_sale=Y`), weight kg -> g, image -> `https://oms.getorio.com/uploads/<acno>/<image>`,
  store = `customer_platform_id`. Vendor name: business name, else its largest store's name.
- Not in Orio's API yet: stock quantity (listed = in stock), variants (one row per product),
  category/brand/description, extra images, orders (`supports_orders = False`, so Orio products
  can't be checked out until the order API is added).

**First super admin + menus:** set `SEED_ADMIN_EMAIL` / `SEED_ADMIN_PASSWORD` in `.env`, then `make seed`. Or: `uv run python -m app.cli create-super-admin you@example.com`. Optional mock catalog/orders: `make seed-demo`.

## Catalog (normalization)

After every successful sync, `normalize_provider` turns changed raw products into the catalog:

```
provider_raw_products --adapter.normalize()--> NormalizedProduct (provider-neutral)
  -> products / product_variants (canonical)   -> product_offers (provider price + stock)
  -> price_history / inventory_history (only on change)
```

- **Duplicate detection** (`catalog/matching.py`): barcode > brand+SKU > brand+title similarity (pg_trgm).
  `>= MATCH_AUTO_THRESHOLD` (0.9) attaches to the existing product; `>= MATCH_REVIEW_THRESHOLD` (0.6)
  creates a new product plus a pending match for admin review. Never auto-merges below the threshold.
- **Marketplace-owned fields**: any product field an admin edits is locked; sync never overwrites it.
- Products removed by a provider get their offers deactivated (`discontinued`); a product with no
  active offers becomes `inactive`. Merged products redirect to their target.
- Every adapter must implement `normalize()` returning `app/modules/providers/normalized.py` models.

## Images

```
offer image URLs -> product_images (sync_product_images, after normalize)
  -> process_image (queue: images): secure download -> validate -> inspect quality
     -> WebP variants (never upscaled) -> VPS cache (image_cache_entries + files)
GET /api/v1/media/{image_id}/{variant}
  hit  -> cached AVIF (browser sends Accept: image/avif) or WebP (ETag, long cache, Vary: Accept)
  miss -> queue generation + 302 to the provider URL; broken source -> fallback image
```

- Provider URLs stay the source of truth; the cache is disposable and regenerates on demand.
- Only `eager_variants` (small, medium) are generated at ingest; others on first request.
- **AVIF** (~25% smaller than WebP) is made on demand: the first AVIF-capable request gets WebP and
  queues the AVIF copy; later ones get AVIF. Encoding is slower, so it never runs at ingest.
  Toggle/quality: `avif_enabled`, `avif_quality` in image settings.
- Cache keys are content-addressed (`sha256(content, variant, size, quality)`): identical images are
  stored once, and a changed source or new quality setting automatically produces new keys.
- Cleanup every 6h: expired entries (sliding TTL), then LRU until under 90% of the size limit.
- Security: https only, provider `allowed_image_domains` allowlist, public-IP check on every redirect
  hop, streaming size limit, header-level dimension check before decoding (decompression bombs).
- Quality statuses: `approved`, `low_resolution`, `blurry`, `invalid`, `inaccessible`, `processing`,
  `processing_failed`.
- **Better images**: a low-res/blurry image triggers a search for a larger version - adapter rules
  (`image_upgrade_candidates`) plus generic CDN rules (Shopify `_200x200`, WordPress `-150x150`,
  `?w=`/`?h=` resizers). A candidate is used only if it passes the same security checks and has
  >= 1.5x the pixels (`upgraded_url`); if it later disappears the original is used again. Checked at
  most weekly per image.
- Near-duplicates (same photo from several vendors) show only the **best** copy (quality, then
  resolution, then admin order). Galleries list an admin-chosen primary first, then good images.
- Admins change quality/TTL/limits/profiles at runtime: `PUT /api/v1/admin/images/settings`.

## Search (OpenSearch)

```
GET /api/v1/products/search?q=&category=&brand=&attr=size:M&min_price=&max_price=&in_stock=&sort=
GET /api/v1/products/suggest?q=          (autocomplete)
```

- PostgreSQL is the source of truth; the index is a projection under the alias `<prefix>-products`.
- Updated automatically after normalize, admin edits, match approvals and image changes
  (`app/workers/dispatch.py`), plus a nightly full rebuild as a safety net.
- Relevance: exact SKU/barcode > all words (typo-tolerant, `fuzziness: AUTO`) > prefix-as-you-type;
  in-stock boost; rating/popularity hooks ready for the ranking phase.
- Facets: brands, categories (with subcategories), price range, in-stock count, attributes.
  Brand/attribute filters use `post_filter`, so multi-select facet counts stay correct.
- Mapping change: bump `MAPPING_VERSION` in `search/index.py`. New fields are added to the live
  index automatically; type changes need `POST /api/v1/admin/search/reindex` (alias swap, no downtime).
- If OpenSearch is down, search falls back to PostgreSQL (`degraded: true`, no facets/typo tolerance).

## Reviews & ratings

```
POST /products/{id}/reviews   -> auto checks -> approved | pending (links, contact details,
                                 blocked words, shouting, spam) ; REVIEWS_REQUIRE_MODERATION=true queues all
PUT/DELETE /reviews/{id}/vote    POST /reviews/{id}/report    POST /reviews/{id}/images
GET /products/{id}/reviews       GET /products/{id}/rating
Admin: /admin/reviews (queue, moderate, logs), /admin/review-reports (resolve), /admin/reviews/import
```

- One review per customer per product (editable; edits are re-checked). Every status change is
  written to `moderation_logs`.
- Ratings count approved reviews only. `rating_adjusted` is a Bayesian average
  (`REVIEWS_BAYES_PRIOR_WEIGHT`), used for search ranking/sorting; `rating_avg` is displayed.
- `REVIEWS_REPORT_THRESHOLD` open reports send an approved review back to moderation;
  upholding a report hides it.
- Review photos are validated, re-encoded to WebP (EXIF/GPS stripped) and stored in
  `REVIEW_IMAGES_DIR` (persistent volume; back it up). Served only while the review is approved.
- Third-party reviews: import only with an `authorization_reference`; shown with attribution.
- `verified_purchase` is a hook (`reviews/service.py: verify_purchase`) for the commerce phase.
- Rate limits (Redis): reviews 10/h, reports 20/h, votes 120/h, image uploads 30/h per user.

## Tracking, ranking & recommendations

```
POST /events                      (batch; anonymous visitors send X-Session-Id)
GET/PUT/DELETE /users/wishlist[/{product_id}]
GET /recommendations              (personalized; cold start -> trending + popular)
GET /recommendations/trending|popular?category=   GET /recommendations/similar/{id}
GET /products/{id}/related        GET /recommendations/recently-viewed
Admin: /admin/ranking-rules, /admin/products/{id}/ranking (explain), /admin/ranking/recompute,
       /admin/recommendations (status), /admin/recommendations/recompute
```

- Events: view/click/cart from the client; wishlist, review and (later) purchase events are recorded
  server-side. Searches are logged and return `search_id`; send it back as `context.search_id` with
  clicks (and `rec_kind` for recommendation clicks) so conversion can be measured.
- `product_stats` (every 15 min): 30-day weighted popularity and trending (today vs. own baseline).
- Ranking (`ranking/factors.py`): 9 normalized factors x admin weights; the most specific active
  rule for a product's category (or ancestor) wins, else the default rule. Scores, factor values and
  contributions are stored (explainable); history is appended on changes >= 0.01. Recomputed hourly,
  on rule changes, and for any product being re-indexed.
- Search multiplies text relevance by `1 + 1.5*in_stock + 2*rank_score`; browsing without a query
  is ordered by rank.
- **Learned signal (optional)**: `POST /admin/ranking/ml/train` fits a logistic regression that
  predicts view -> cart/purchase conversion from non-engagement factors (rating, reviews, price,
  availability, image, freshness). Needs >= 50 products with >= 20 views and >= 30 conversions,
  and must beat the constant baseline on a held-out 20% (otherwise `rejected`). Nothing changes
  until an admin activates it with `PUT /admin/ranking/ml {model_id, alpha}`:
  `score = (1 - alpha) * rules + alpha * ml` (alpha <= 0.5; 0 = off). `GET /admin/ranking/ml` shows
  metrics and per-feature odds ratios. Retrained weekly; swapped in only if `auto_update` is on.
- Related ("also viewed"): same visitor + same day co-occurrence, cosine-scored, every 6h;
  sessions touching > 50 products/day are ignored. Each run is recorded in `model_versions`.

## Stores

Providers that host several sellers expose stores (`supports_stores` + `list_stores()` on the
adapter); products reference them via `store_external_id`.

```
GET /stores?q=&city=          storefronts (active only) with product counts
GET /stores/{slug}            store page; its products: GET /products/search?store=<slug>
Admin: GET /admin/stores, PATCH /admin/stores/{id}  {name, city, description, logo_url, hidden}
```

- Stores sync at the start of each normalize run; offers are linked to their store ("sold by" on
  product offers).
- A store the provider stops listing becomes `closed` (reopens automatically); an admin can hide a
  store (`hidden`, never changed by sync). Offers of non-active stores are switched off
  (`store_blocked`), so the products vanish from listings, search and checkout - and exactly those
  offers come back when the store is active again. Admin-edited store fields are locked.

## Checkout & orders (cash on delivery)

```
POST /checkout/quote                 cart -> per-vendor groups, vendor delivery fees, totals, problems
POST /checkout/orders                guest or logged-in; header Idempotency-Key (one per checkout)
GET  /orders/track?number=&token=    guest tracking link (token returned once at checkout)
GET  /orders/track?number=&phone=    or order number + phone
GET  /users/orders[/{number}]        logged-in history
Admin: /admin/orders, /admin/orders/{id}, /admin/vendor-orders/{id}/retry|state|cancel
       /admin/vendor-orders/{id}/api-logs, /admin/customers/history?phone=, /admin/vendors/performance
```

- Vendors = providers. Each vendor's part of an order is a **vendor order** with that vendor's
  delivery fee (`delivery_fee` on the provider) and its own COD amount; it is sent to the vendor's
  order API right away (no confirmation step) by the sync worker.
- Offer choice: cheapest active, in-stock offer from a vendor whose adapter can take orders
  (`supports_orders`). Offers are row-locked while ordering (no overselling) and stock is reserved
  locally until the next vendor sync.
- Safety: `Idempotency-Key` makes retried/double-clicked checkouts return the same order;
  `expected_total` refuses the order with a fresh quote if prices changed (409 `quote_changed`).
- **Vendors verify orders** (fake-order checks, confirmation calls) - we don't. We keep what they
  report, for later use (own fraud checks, vendor scoring, disputes):
  - `vendor_status` (their wording), a normalized `cancel_reason` (fake_order,
    customer_unreachable, customer_refused, customer_request, out_of_stock, address_issue,
    vendor_issue, other) + their note, and `confirmed_at` / `shipped_at` / `closed_at`;
  - `vendor_order_api_logs`: every order-API call (place/lookup/get/cancel) with request,
    response, error and duration; customer name/phone/email/address are masked (the order row
    already has them). Retention: `RETENTION_VENDOR_API_LOGS_DAYS` (0 = keep);
  - customer history per phone (orders, delivered/cancelled/returned, reasons, informational
    flags such as `flagged_fake_by_vendor`, `often_refuses_delivery`) - shown on the admin order
    detail; nothing is blocked automatically;
  - vendor performance (acceptance, delivery, cancel and return rates, reasons, time to confirm /
    deliver, API error rate and latency) for any period.
  Vendor adapters map their statuses/reasons into `VendorOrderResult` (`vendor_status`,
  `cancel_reason`, `reason_text`).
- Submission retries with backoff (30 s ... 30 min, 5 attempts); before each retry the vendor is
  asked whether it already has our reference, so a timeout never creates a duplicate order.
  Permanent rejections or exhausted retries -> `failed` + order `action_required` (admin retries).
- Vendor statuses are polled every 5 min (submitted -> confirmed -> shipped -> delivered);
  delivered = COD collected. Admins can set states manually for vendors without a status API.
- Purchases feed ranking (sales) and make reviews `verified_purchase` (logged-in buyers).
- Rate limits: 10 orders/h per IP, 5/h per phone; tracking 30/15 min per IP.
- **Each real vendor adapter implements** `place_order`, `lookup_order`, `get_order`
  (and optionally `cancel_order`) from `providers/order_contract.py` once its API docs are in.

## Administration & analytics

```
/admin/analytics                         overview (catalog health, moderation queues, 24h traffic)
/admin/analytics/sync|products|products/{id}|search|recommendations|ranking|images|engagement
/admin/audit-logs                        every admin mutation (actor, action, resource, status)
/admin/users  /admin/roles  /admin/permissions
/admin/brands/{id} (rename) /admin/brands/{id}/merge   /admin/categories/{id} (rename)
```

- **Audit**: ASGI middleware records every POST/PUT/PATCH/DELETE under `/admin` - including
  denied attempts - with secrets redacted (passwords, tokens, keys, provider credentials).
- **RBAC**: permissions are seeded by migrations; create roles from them and assign roles to users.
  `admin` always has every permission; you can't deactivate yourself or drop your own admin role.
  Deactivating a user immediately invalidates their tokens.
- **Analytics** reads `product_daily_stats` (hourly idempotent rollup of events), `search_events`
  (CTR via `search_id`, zero-result queries), recommendation clicks -> add-to-cart, ranking
  distribution/movers, sync success rates, image quality and cache usage.
- `/ready`: 503 if PostgreSQL or Redis is down; OpenSearch is reported as `degraded` (search falls back).

| Permission | Grants |
|---|---|
| `providers:read/manage/sync` | provider config, credentials, sync |
| `catalog:read/manage` | products, mappings, matches, brands, categories, ranking rules, search admin |
| `images:read/manage` | images, cache, image settings |
| `reviews:read/moderate` | review queue, reports, imports |
| `analytics:read` | dashboards |
| `users:manage` | users, roles |
| `audit:read` | audit log |

## API documentation

- [`docs/API.md`](docs/API.md): guide for the website/portal teams (auth, search, checkout, errors).
- [`docs/LOAD_TEST.md`](docs/LOAD_TEST.md): load test (~215 req/s, 0 errors on 4 workers) and scaling knobs.
- [`docs/openapi.json`](docs/openapi.json): full reference. Regenerate with `make openapi` after API
  changes; CI fails if it is stale. Interactive docs: `/docs` (disabled in production).

## Data retention

Off by default (everything kept). Set `RETENTION_*_DAYS` per table (events, search events, audit
logs, sync logs, price history, ranking history); a daily job deletes older rows in small batches.
Safe minimums are enforced (events >= 60 days because recommendations read 60 days back).
Daily rollups keep dashboards working after raw events are gone. Status: `GET /admin/system/retention`.
Orders and reviews are never deleted by retention.

## Celery queues

| Queue | Work |
|---|---|
| `sync` | provider sync, pricing/inventory |
| `images` | download, validate, WebP generation (separate worker, memory-capped) |
| `search` | OpenSearch indexing |
| `default` | everything else |

## Production (VPS)

Domains: website `bazarify.app`, portal `portal.bazarify.app`, API `api.bazarify.app`.

```bash
cp .env.example .env      # APP_ENV=production, fresh SECRET_KEY + CREDENTIALS_ENCRYPTION_KEY,
                          # POSTGRES_*, API_DOMAIN, LETSENCRYPT_EMAIL, production CORS_ORIGINS
docker compose up -d --build                  # nginx starts with a temporary certificate
sh docker/init-letsencrypt.sh                 # once, after DNS api.bazarify.app -> VPS IP
echo "$ADMIN_PASSWORD" | docker compose exec -T api python -m app.cli create-super-admin you@example.com --password-stdin
curl https://api.bazarify.app/ready           # {"status":"ok","database":"up","redis":"up","search":"up"}
```

- **HTTPS**: Let's Encrypt via `certbot` (renews every 12h, nginx reloads every 12h). HTTP -> HTTPS
  redirect, HTTP/2, HSTS and security headers. Requests for any other host name are dropped
  (unknown host on :80, TLS handshake rejected for unknown SNI). `LETSENCRYPT_STAGING=1` tests
  issuance without hitting rate limits.
- **CORS**: only the origins in `CORS_ORIGINS` (website + portal) may call the API from browsers.
- **URLs**: `PUBLIC_API_URL` (set automatically to `https://$API_DOMAIN` in compose) makes image and
  download URLs absolute, since the website and portal are on other domains.
- Nginx overwrites `X-Forwarded-For` with the real client IP (no spoofing) and resolves the API
  per request (API redeploys never need an nginx restart).
- After changing `docker/backup.sh`, recreate the service: `docker compose up -d --force-recreate backup`.

Verified end to end with this exact stack: migrations, admin bootstrap, HTTPS + redirects + host
filtering, CORS, provider sync on the sync worker, image processing on the images worker, search,
WebP delivery, analytics, audit logging, rate limits, backup-now and zip download.

## Backups

The `backup` service runs `docker/backup.sh` daily at `BACKUP_AT` (UTC, default 02:30): a
compressed `pg_dump` + the review-image volume, verified (`pg_restore --list`, SHA-256) and
published atomically. Keeps `BACKUP_KEEP_DAILY` (7) daily and `BACKUP_KEEP_WEEKLY` (4) Sunday
copies (hard-linked). Each run appears in `GET /admin/system/health` -> `jobs.last_runs.backup`.

**Download from the admin panel**: `POST /admin/backups` (backup now, ready in ~30 s) ->
`POST /admin/backups/download-link {"name": "daily/<timestamp>"}` -> open the returned
`https://api.bazarify.app/api/v1/backups/download?token=...` in a browser to download a zip
(`db.dump`, `review-images.tgz`, `SHA256SUMS`, restore `README.txt`). The link works **once** and
expires after 10 minutes; requires the `backups:manage` permission; every download is audited.
The zip contains all customer accounts (hashed passwords) - store it securely.

```bash
docker compose exec backup sh /usr/local/bin/backup.sh now          # ad-hoc backup (server)
docker compose exec backup ls /backups/daily                         # list
docker compose stop api worker-sync worker-images beat               # restore (destructive):
docker compose run --rm -e CONFIRM=yes backup sh /usr/local/bin/restore.sh daily/<timestamp>
docker compose up -d && curl -X POST .../api/v1/admin/search/reindex  # then rebuild search
```

Restore was drill-tested (delete/alter data -> restore -> data and review photos back).
Backups live on the VPS (`BACKUP_DIR`); download a zip regularly so a copy exists off the server.

## Monitoring

- `GET /admin/system/health`: disk per filesystem (warning/critical at `DISK_WARN_PCT`/
  `DISK_CRITICAL_PCT`), database and largest tables, Redis memory and queue backlogs, OpenSearch
  health + disk (it goes read-only at 95%), last runs of ranking/recommendations/backups.
- `check_disk` (every 15 min) logs warnings/errors; at critical it evicts half of the disposable
  image cache.
- Errors go to structured JSON logs (`docker compose logs`); set `APP_VERSION` (e.g. git SHA)
  to tag the running build.
- Every failed/retried Celery task is logged as `task_failed` / `task_retry` (JSON logs in prod).

## CI

`.github/workflows/ci.yml` (push/PR): ruff + format + mypy; migrations up, `alembic check`,
down to base and up again; full test suite with coverage against real Postgres, Redis and
OpenSearch; Docker image build and compose validation; `shellcheck` on ops scripts.
Locally: `uv run pre-commit install` runs ruff and mypy on every commit.

## Email

- Outbox: an email row (`notifications`) is written in the same transaction as its cause, so
  nothing is lost or sent for a rolled-back action. A worker sends it (kicked after commit, polled
  every 20 s), retries up to 6 times, and then clears the body (one-time links aren't kept).
- Emails: password reset, order placed (with guest tracking link), shipped / delivered /
  cancelled. Only sent if the customer gave an email. Templates: `notifications/templates`
  (HTML is auto-escaped; text version included).
- Production: `EMAIL_BACKEND=smtp` + `SMTP_*` (any provider: Brevo, Mailgun, SES, Zoho...). Set
  SPF/DKIM for bazarify.app at the provider, or mail lands in spam.

## Roles, permissions & menus

- `super_admin` (built in) has every permission; it creates other roles (admin, pm, ...) in the
  portal and assigns permissions + users. `customer` is for shoppers. Nobody can grant more than
  they have; the last active super admin can't be removed.
- Permissions: `catalog:*`, `providers:*`, `images:*`, `reviews:*`, `orders:*`, `analytics:read`,
  `audit:read`, `backups:manage`, `users:manage`, `roles:manage`, `menus:manage`.
- Menus (`menus` table, any depth) come from the backend: `GET /admin/me` returns the user's
  permissions and only the menu items they may see. Seeded defaults match the portal sections and
  are editable by the super admin.

## Authentication

- Access tokens: 15 min. Refresh tokens: 30 days, stored server-side, **rotated on every refresh**
  (store the new one). Replaying an already-rotated refresh token revokes that whole session
  (theft detection); a 10 s grace window avoids false alarms when two tabs refresh at once.
- `POST /auth/logout` ends one session; `POST /auth/logout-all` ends all of a user's sessions.
  Deactivated users are rejected immediately.
- Rate limits (per IP unless noted): login 30/15 min + **10/15 min per email**, register 10/h,
  refresh 300/h, search 120/min, suggest 300/min, events 600/h; plus per-user review limits.
  429 responses include `Retry-After`. Unknown emails cost the same time as wrong passwords.

## Status

- [x] Phase 1: foundation, auth (JWT access/refresh, argon2), RBAC, health/readiness, Docker
- [x] Phase 2: provider adapter framework, sync engine (full/incremental, scheduled + manual), logs, admin APIs
- [ ] Phase 2b: real provider adapters (needs each provider's API docs)
- [x] Phase 3: canonical catalog, variants, offers, price/inventory history, duplicate detection + admin review, catalog APIs
- [x] Phase 4: image pipeline (secure fetch, validation, quality checks, WebP variants), VPS cache (TTL + LRU), delivery, admin
- [x] Phase 5: OpenSearch search (typo tolerance, SKU/barcode lookup, filters, multi-select facets, suggestions), zero-downtime reindex, DB fallback
- [x] Phase 6: reviews & ratings (moderation, votes, reports, photos, confidence-adjusted rating, authorized imports)
- [x] Phase 7: behavior tracking, wishlist, engagement stats, rule-based ranking (explainable, per-category), recommendations
- [x] Phase 8: analytics dashboards, daily rollups, audit log, RBAC/user admin, brand merge, readiness checks
- [x] Phase 9 (commerce): cash-on-delivery checkout, per-vendor orders via vendor APIs, tracking, admin
- [x] Email notifications (password reset, order emails), AVIF images, learned ranking signal
- [ ] Future: online payments, SMS notifications, frontend integration
