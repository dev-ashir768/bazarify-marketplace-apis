# Bazarify API: Knowledge Base

Everything about the **backend** (`marketplace-apis`, GitHub `dev-ashir768/bazarify-marketplace-apis`, branch `main`):
what it does, the exact stack and versions, how the code is organised, how to run, test and deploy it, and the traps already hit.

> Read from the repo on **2026-12-30** (`pyproject.toml`, `uv.lock`, `docker-compose.yml`, `.github/workflows`, source).
> Versions are the ones locked in `uv.lock` unless marked *declared*. No secrets here, only variable **names**.
> Sibling docs: the website and portal each have their own `docs/KNOWLEDGE_BASE.md`; the cross-project overview is
> `/Users/ashirarif/bazarify/docs/KNOWLEDGE_BASE.md`. Client-facing API guide: [`API.md`](API.md). Endpoint reference: [`openapi.json`](openapi.json).

---

## 1. Role in the platform

Bazarify is a **multi-vendor marketplace for Pakistan** (PKR, cash on delivery). Vendors are not onboarded by hand: products are
**synced from provider APIs** (today **Orio OMS**) into our PostgreSQL by workers. Customers are served only from our DB and
OpenSearch, never live from a provider.

This API serves two clients:

| Client | Base | Auth |
|---|---|---|
| Website `https://bazarify.app` | `https://api.bazarify.app/api/v1` (public routes) | optional customer Bearer token + `X-Session-Id` |
| Portal `https://portal.bazarify.app` | same host, `/admin/*` routes | staff Bearer token, RBAC |

```
Provider APIs (Orio ...) --Celery beat--> sync jobs (queue sync)
   provider_raw_products --normalize--> products / variants / offers   (PostgreSQL = source of truth)
   images (queue images) -> WebP/AVIF disk cache (+ optional AI 2x upscale)
   ranking engine -> scores ; OpenSearch index (projection) <- search, suggest, facets
   FastAPI: public/* (customers)  and  admin/* (staff)
```

---

## 2. Tech stack and versions

| Layer | Technology | Version |
|---|---|---|
| Language | Python | **3.12** (`requires-python >=3.12`; image `python:3.12-slim`) |
| Package manager | uv | image pins **0.9.0**; `uv.lock` |
| Framework | FastAPI / Starlette | 0.165.0 / 1.10.0 |
| Servers | Uvicorn / Gunicorn | 0.55.0 / 27.0.1 (`gunicorn -k uvicorn.workers.UvicornWorker`, `WEB_CONCURRENCY=4`) |
| Validation, config | Pydantic / pydantic-settings | 2.14.4 / 2.16.3 |
| ORM + driver | SQLAlchemy (async) / asyncpg | 2.1.9 / 0.32.0 |
| Migrations | Alembic | 1.20.1 |
| Database | PostgreSQL | **16** (`pg_trgm` for title matching) |
| Queue, cache | Celery / Kombu / redis-py / Redis server | 5.7.0 / 5.7.0 / 8.2.0 / **7** |
| Search | OpenSearch server / `opensearch-py[async]` | **2.17.1** / 3.2.0 |
| Images | Pillow / OpenCV contrib headless / NumPy | 13.0.0 / 4.14.0.94 (pinned `>=4.11,<5`) / 2.5.5 |
| Fuzzy matching | rapidfuzz | 3.14.7 |
| HTTP, retries | httpx / tenacity | 0.29.0 / 9.2.1 |
| Auth, crypto | PyJWT / argon2-cffi / cryptography | 2.15.1 / 25.1.0 / 51.0.0 |
| Rate limiting | slowapi (Redis) | 0.1.10 |
| Logging | structlog (JSON in production) | 26.1.0 |
| Email templates | Jinja2 | 3.1.6 |
| Tests | pytest / pytest-asyncio / pytest-cov | 9.2.0 / 1.5.0 / 7.1.0 |
| Lint, types | ruff / mypy | 0.17.6 / 2.4.1 (**strict**, pydantic plugin) |
| Other dev | testcontainers, aiosmtpd, pre-commit | declared minimums 4.15.0, 1.4.6, 4.7.0 |

Style: ruff line length **110**, rules `E F I B UP S ASYNC RUF` (ignores `S101`, `S105`); migrations are excluded from lint.
Python generics use PEP 695 syntax (ruff `UP047`).

---

## 3. Repository layout

```
app/
  main.py            app factory: middleware, routers, error handlers
  models.py          registry of every model (Alembic AND Celery import it)
  cli.py             python -m app.cli create-super-admin <email>
  core/              config, db, security (JWT, argon2), deps, exceptions, logging, rate_limit,
                     security_headers, website_cache (storefront revalidate), crypto (Fernet), openapi, phone, text
  api/v1/
    public/          auth, products, search, stores, reviews, orders, tracking, recommendations,
                     promotions, banners, media, users
    admin/           access, analytics, backups, banners, catalog, customers, images, menus, orders,
                     promotions, providers, ranking, reviews, search, sources, store_order, stores, system
    health.py        GET /health
  modules/<domain>/  business logic
  workers/           celery_app.py (queues, beat schedule), dispatch.py (post-commit enqueueing)
migrations/versions/ 29 Alembic revisions (2026-12-02 .. 2026-12-17)
tests/unit, tests/integration
docker/              Dockerfile, backup.sh, restore.sh, init-letsencrypt.sh, nginx/, docker-compose.dev.yml
docs/                API.md, openapi.json (generated, committed), LOAD_TEST.md, KNOWLEDGE_BASE.md
scripts/             seed.py, seed_demo.py, export_openapi.py, loadtest.py, download_models.sh
var/                 local backups, image-cache, review-images, banner-images (gitignored data)
```

**Module convention:** `models.py` (tables), `schemas.py` (Pydantic), `repository.py` (queries only), `service.py` (business logic, raises
`AppError`, never `HTTPException`), `tasks.py` (Celery). Routers stay thin: parse, call service, return schema.
Rules: new model modules **must** be imported in `app/models.py`; every schema change ships a migration; provider-specific code lives only in
`modules/providers/adapters/<provider>/`; secrets come from env and the logger redacts known keys.

### Domain modules (`app/modules`)

| Module | Responsibility |
|---|---|
| `providers` | Provider records (`BZ-V-0001` codes), adapters (`orio`, `mock`), sync engine, sync jobs/logs, encrypted credentials |
| `sources` | Vendor directory (Orio: about 6,000 vendors, about 200 with products); admins import chosen vendors/stores |
| `catalog` | Raw to normalized products, duplicate matching (barcode, brand+SKU, title similarity), categories, locked admin edits |
| `pricing` | Offers, price and inventory history |
| `images` | Secure fetch, quality grading, WebP/AVIF variants, disk cache (TTL/LRU), near-duplicate pick, better-image upgrade, optional EDSR 2x upscaler |
| `search` | OpenSearch mapping, query builder, suggest, phrase suggestions, diversify, reindex, PostgreSQL fallback |
| `ranking` | Rule-based score (9 factors), optional learned model, stats and rollups |
| `recommendations` | For you, trending/popular, similar, also viewed |
| `promotions` | Seasonal boosts (stores/categories/keywords/products) and home shelf |
| `storeorder` | Admin-chosen leading stores mixed 3-at-a-time, featured products per store |
| `reviews` | Reviews, moderation, votes, reports, photos, Bayesian rating |
| `orders` | COD checkout, vendor orders, status sync, order insights, vendor API logs |
| `users` | Customers and staff, Google sign-in, addresses, refresh tokens, password reset |
| `menus` | DB-driven portal sidebar |
| `content` | Home banners |
| `tracking` | Product and search events, wishlist, recently viewed |
| `analytics` | Daily rollups, executive dashboard |
| `notifications` | Email outbox (console or SMTP) |
| `audit` | Audit log of staff actions |
| `backups`, `system` | DB backups and schedule, health, disk checks, retention |

About 55 tables. `openapi.json` has **158 paths** (about 127 admin and 59 public operations).

---

## 4. How it works

### 4.1 Provider sync and catalog

```
Celery beat (5 min) -> schedule_due_syncs -> run_sync_job (queue sync)
  adapter.iter_products() -> hash diff + upsert provider_raw_products ; full sync marks unseen as is_present=false
normalize_provider -> products / product_variants -> product_offers -> price_history / inventory_history (on change only)
```

- One active job per provider (partial unique index); stuck jobs expire. Credentials are Fernet-encrypted (`CREDENTIALS_ENCRYPTION_KEY`).
- **Matching** (`catalog/matching.py`): `>= MATCH_AUTO_THRESHOLD` (0.9) attaches to an existing product; `>= MATCH_REVIEW_THRESHOLD` (0.6) creates a
  product plus a pending match for admin review. Admin-edited fields are locked and never overwritten by sync.
- Adding a provider: subclass `ProviderAdapter` in `adapters/<name>/adapter.py`, `@register_adapter("<name>")`, import it in `adapters/__init__.py`.
- Orio import: `POST /admin/sources/{id}/vendors/{vid}/import` creates a provider and runs the first full sync; resync every 6 h; directory refresh daily.
  Orio gives no stock quantity, variants, brand or description (listed means in stock).

### 4.2 Images

Provider URLs stay the source of truth. `process_image` (queue `images`): https-only secure download (allowlist, public-IP check per redirect hop,
size and dimension limits) -> quality grade (`approved`, `low_resolution`, `blurry`, `invalid`, `inaccessible`, `processing`, `processing_failed`) ->
WebP variants (AVIF on demand) -> content-addressed disk cache. Cleanup every 6 h (TTL then LRU to 90 percent). Low-resolution photos can be upscaled 2x
with **EDSR_x2** (OpenCV `dnn_superres`, CPU; model file `models/EDSR_x2.pb` pinned by SHA-256 in the Dockerfile; runtime switch `enhance_enabled`;
peaks near 1.5 GB RAM per photo). Served by `GET /api/v1/media/{image_id}/{variant}`. Daily retry for failed ones; admin problem breakdown endpoint.

### 4.3 Search

- Index alias `bazarify-products` (`<OPENSEARCH_INDEX_PREFIX>-products`); **`MAPPING_VERSION = 6`** in `search/index.py`. Analyzer `stemmed`
  (lowercase, asciifolding, possessive, `light_english`). No synonym list (not maintainable).
- Query (`search/query.py`): filler words dropped; exact word match boosted x8 over fuzzy (`AUTO:5,8`); description exact-only; text score multiplied by
  `1 + in-stock boost + rank_score`, so ranking never beats what the customer typed.
- `GET /products/suggest` returns products plus **phrases** mined from titles (`search/phrases.py`).
- Browse without `q` and `sort=popularity` is switched to `relevance` while any promotion is live (otherwise boosts are ignored).
- OpenSearch down: falls back to PostgreSQL (`degraded: true`).
- Mapping change: bump `MAPPING_VERSION`, deploy, then **Reindex** from the portal (alias swap, no downtime).

### 4.4 Ranking, promotions and store order

- Score = weighted mean (0..1) of: `rating`, `review_confidence`, `popularity`, `sales`, `price_competitiveness`, `availability`, `image_quality`,
  `engagement`, `freshness`. Weights editable per category in the portal; hourly recompute.
- **Promotions:** strength Light/Medium/Strong = weight 2/5/12 as `function_score` filters; cached 30 s in process; optional home shelf (`GET /promotions/home`).
- **Store order:** per round 3 products from each listed store in order, then 3 from all others. Applies to home (Product wise, Store wise) and category pages,
  not to text search, a single-store view, or non-relevance/popularity sorts. A 600-item window (`MIX_WINDOW`) is reordered in Python (`storeorder/mix.py`);
  beyond it, plain paging. Featured products lead inside their store. `/stores` list follows the same order.

### 4.5 Auth and permissions

- JWT **HS256**, access **15 min**, refresh **30 days** (rotating, hashed in `refresh_tokens`); passwords with **argon2**; Google Sign-In with avatar sync.
- Anonymous visitors send `X-Session-Id` (client UUID) for recently viewed, recommendations, tracking.
- Staff: roles to permissions (for example `catalog:manage`, `catalog:read`, `orders:read`, `customers:read`, `images:manage`, `analytics:read`,
  `reviews:read`, `providers:read`, `users:manage`, `roles:manage`, `menus:manage`, `backups:manage`, `audit:read`). `is_super_admin` bypasses checks.
- Errors always `{"error": {"code","message","request_id","fields"?}}`; every response carries `X-Request-ID`.
- Security headers middleware; OpenAPI/docs disabled in production; production refuses a weak `SECRET_KEY`.
- Rate limits (slowapi/Redis), for example reviews 10/h, reports 20/h, votes 120/h, image uploads 30/h per user.

### 4.6 Orders

COD only. `OrderStatus`: `placed`, `processing`, `partially_shipped`, `shipped`, `partially_delivered`, `delivered`, `cancelled`, `action_required`.
`PaymentStatus`: `cod_pending`, `cod_collected`, `not_collected`. One `vendor_order` per provider; dispatch to the vendor is behind **`ORIO_ORDERS_ENABLED`**
(keep `false` until a test order is explicitly approved). Vendor statuses sync every 5 min; emails via the outbox.

### 4.7 Celery

Queues `default`, `sync`, `images`, `search`; routing by module path. `acks_late`, reject on worker loss, prefetch 1, JSON, UTC.
Beat (seconds): provider scheduler 300, normalize pending 600, email outbox 20, vendor order sync 300, product stats 900, disk check 900, analytics rollup 3600,
ranking recompute 3600, related recommendations 21600, image cache cleanup 6 h, retention and refresh-token prune daily, ranking ML retrain weekly.

---

## 5. Configuration (`.env`, names only)

`APP_ENV`, `SECRET_KEY`, `CREDENTIALS_ENCRYPTION_KEY`, `REVALIDATE_SECRET`, `CORS_ORIGINS`, `PUBLIC_API_URL`, `API_DOMAIN`, `API_HOST_BIND`, `API_HOST_PORT`,
`FRONTEND_URL`, `PORTAL_URL`, `POSTGRES_USER/PASSWORD/DB`, `DATABASE_URL`, `REDIS_URL`, `OPENSEARCH_URL`, `OPENSEARCH_INDEX_PREFIX`, `ORIO_API_TOKEN`,
`ORIO_API_BASE_URL`, `ORIO_ORDERS_ENABLED`, `ORIO_CITIES_TOKEN`, `SEED_ADMIN_EMAIL/PASSWORD`, `IMAGE_*` (cache dir/size/TTL, WebP quality, dimension and blur
limits, enhance flags), `REVIEWS_*`, `REVIEW_IMAGES_DIR`, `BANNER_IMAGES_DIR`, `EMAIL_BACKEND`, `SMTP_*`, `GOOGLE_CLIENT_IDS`, `RETENTION_*_DAYS`,
`DISK_WARN_PCT/DISK_CRITICAL_PCT`, `BACKUP_DIR`, `APP_VERSION`, `RATE_LIMITS_ENABLED`, `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `WEB_CONCURRENCY`.
Files: `.env`, `.env.development`, `.env.production` (gitignored), `.env.example` (committed template).
Connection budget: API 4 workers x (pool 10 + overflow 10) = 80, plus Celery and backup, within Postgres `max_connections=200`.

---

## 6. Run, test, lint

| Task | Command |
|---|---|
| Start Postgres, Redis, OpenSearch | `make infra` (needs `.env`) |
| Migrate | `make migrate` |
| Run API | `make dev` then `http://localhost:8003/docs` |
| Worker | `make worker` (all queues) |
| Seed super admin + menus | `make seed` (with `SEED_ADMIN_*`) or `uv run python -m app.cli create-super-admin <email>` |
| Demo data (never production) | `make seed-demo` |
| Tests | `make test` (separate `<db>_test` database, recreated each run) |
| Lint | `make lint` (ruff check, ruff format --check, mypy) ; `make fmt` to fix |
| New migration | `make migration m="message"` |
| Regenerate contract | `make openapi` (`uv run python scripts/export_openapi.py`), commit `docs/openapi.json` |

Local scripts need `PYTHONPATH=.`. macOS `sed -i` needs `sed -i ''`.

**CI** (`.github/workflows/ci.yml`): `uv sync --frozen`, ruff, ruff format check, mypy, `export_openapi.py --check`; pytest with Postgres 16, Redis 7,
OpenSearch 2.17.1, `alembic upgrade head` + `alembic check` + downgrade-to-base round trip, coverage; shellcheck on `docker/*.sh`.

**Known test notes:** `test_order_insights::test_fake_order_rejected_by_vendor` is occasionally flaky; `test_backups`, `test_email`, `test_errors::test_error_shapes`
fail in some local environments. Last full run: 160 passed, 1 flaky failure (those three files excluded).

---

## 7. Deployment

Production: one cPanel/Apache VPS (OpenVZ, no swap). The API runs with Docker Compose; container port 8000 is published on `127.0.0.1:8003` and Apache proxies
`api.bazarify.app` to it. The compose `nginx` and `certbot` services are **not used** there.

```bash
cd ~/marketplace-apis && git pull origin main && docker compose up -d --build api worker-sync beat
```

- **Never plain `docker compose up -d`** (it starts the unused nginx). Add `worker-images` to the list when image code changed.
- `migrate` runs automatically before `api` (`service_completed_successfully`).
- Memory limits: api 2 GB, worker-sync 1.5 GB, worker-images 2.5 GB (concurrency 1, `--max-memory-per-child`), OpenSearch 2 GB (1 GB heap).
- After a mapping bump, run **Reindex** from the portal. After API contract changes, rebuild the website and portal (their `gen:api` reads this repo's `docs/openapi.json`).
- Backups: `backup` service runs `docker/backup.sh` into `BACKUP_DIR`; restore with `docker/restore.sh`. Disk warn/critical thresholds free the image cache when critical.
- House rules: commit/push only when the owner says so; never commit `.env*`; the owner runs server commands; keep `ORIO_ORDERS_ENABLED=false` by default.

---

## 8. Operational lessons

| Symptom | Cause | Fix |
|---|---|---|
| API and Apache killed (OOM) | Stuck `wget` crons from another system plus the upscaler worker | Container limits, one image worker, upscale source cap 300 px, timeouts on cron `wget` |
| Disk 98 percent, OpenSearch stuck | Old backups, docker build cache, npm cache | Prune; restart OpenSearch after freeing space |
| Irrelevant search results | Fuzzy matching on short words and description | Filler removal, exact-first boost, stemming |
| Promotions ignored on home and category | Browse sorted by `popularity` (field sort) | Switch to relevance while boosts are live |
| Images Inaccessible/Failed | Vendor hosts, odd formats | More formats, daily retry, problems breakdown endpoint |

## 9. Glossary

**Provider/vendor:** an external catalog source (an Orio account). **Offer:** one provider's price and stock for a canonical **product**.
**Normalize:** raw provider product to neutral catalog model. **Reindex:** rebuild the OpenSearch index from PostgreSQL and swap the alias.
**Promotion:** time-boxed ranking boost. **Store order:** permanent lead order of stores.
