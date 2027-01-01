# Bazarify API: Coding Rules

Rules the codebase already follows and CI enforces. Related: [ARCHITECTURE.md](ARCHITECTURE.md), [TECH_STACK.md](TECH_STACK.md), [API_REFERENCE.md](API_REFERENCE.md).

## 1. Structure

Every domain lives in `app/modules/<name>/` with the same files:

| File | Responsibility |
|---|---|
| `models.py` | SQLAlchemy tables |
| `schemas.py` | Pydantic request and response models |
| `repository.py` | Database queries only |
| `service.py` | Business logic. Raises `AppError` subclasses, **never** `HTTPException` |
| `tasks.py` | Celery tasks |

- Routers (`app/api/v1/public`, `app/api/v1/admin`) stay thin: parse input, call a service, return a schema. They never query the database directly.
- Every new model module **must be imported in `app/models.py`** (Alembic and Celery both rely on it for foreign keys).
- Provider-specific code lives **only** in `app/modules/providers/adapters/<provider>/`. A new provider subclasses `ProviderAdapter`, is decorated with `@register_adapter("<name>")` and imported in `adapters/__init__.py`. No core change.

## 2. Database

- Every schema change ships with an **Alembic migration** (`make migration m="message"`). CI runs `alembic upgrade head`, `alembic check`, and a downgrade-to-base round trip, so migrations must be reversible and match the models.
- Migrations that add admin menus or permissions insert them in the migration itself (the portal sidebar is data).
- Money is a decimal string in the API (`"1499.00"`), currency PKR. Times are timezone-aware UTC.
- Async everywhere: `AsyncSession`, asyncpg, `httpx.AsyncClient`. No blocking calls in request handlers (ruff `ASYNC` rules are on).

## 3. Errors and responses

- Raise `AppError` subclasses from services. The app converts them to the single error shape:
  `{"error": {"code", "message", "request_id", "fields"?}}` for **every** endpoint and status (404, 405, 422, 500 included).
- 422 adds `fields: [{field, location, message}]` so forms can mark each input.
- Every response carries `X-Request-ID`. Do not invent other error formats.
- List endpoints use `?limit=&offset=` and return `items`, `total`, `limit`, `offset`.

## 4. Security

- Secrets come from environment variables, never from code or commits. `.env`, `.env.development`, `.env.production` are never committed; only `.env.example`.
- The logger redacts known secret keys. Never log tokens, passwords or credentials.
- Provider credentials are Fernet-encrypted (`CREDENTIALS_ENCRYPTION_KEY`) and never returned by any endpoint.
- Passwords use argon2. Access tokens are short (15 min); refresh tokens rotate and are stored hashed.
- Admin routes require a permission (`catalog:manage`, `orders:read`, ...). Check permissions in the dependency, not inside business logic.
- Outbound image fetches: https only, allowlist, public-IP check on every redirect hop, size and dimension limits.
- Production refuses a weak `SECRET_KEY`; OpenAPI docs are disabled in production.
- Rate-limit anything a visitor can spam (reviews, reports, votes, uploads, auth).

## 5. Style and typing

- **ruff:** line length **110**, target `py312`, rules `E F I B UP S ASYNC RUF`, ignores `S101` and `S105`. Tests also ignore `S311`. Migrations are excluded.
- **mypy:** `strict = true` with the pydantic plugin. Celery and Kombu are the only modules allowed to miss stubs.
- Use PEP 695 generics (`def f[T](...)`), not `TypeVar`, because ruff `UP047` flags the old form.
- Format with `ruff format`; run `make fmt` to fix and `make lint` to check (ruff check, ruff format check, mypy).

## 6. Celery tasks

- Route by module path in `workers/celery_app.py`: `providers`, `catalog`, `orders`, `pricing`, `sources` go to `sync`; `images` to `images`; `search` to `search`. A task in a new area needs a route.
- Tasks are idempotent (`acks_late` and `task_reject_on_worker_lost` are on, prefetch 1). They may run twice.
- Enqueue after commit through `workers/dispatch.py`, not inside an open transaction.
- Heavy work (images, upscaling) never runs in the `sync` queue. The image worker runs with concurrency 1 and a memory cap.

## 7. API contract

- `docs/openapi.json` is generated and **committed**. After any API change run `make openapi` (`uv run python scripts/export_openapi.py`) and commit it. CI runs it with `--check` and fails on a diff.
- Website and portal then run `pnpm gen:api` and commit their regenerated `types/api.d.ts`.
- `/api/v1` only grows (new fields, new endpoints). A breaking change would ship as `/api/v2`.
- Give response fields a real type. A field with a default is optional in the generated TypeScript; make it required in the response model if the client relies on it.

## 8. Tests

- `tests/unit` for pure logic, `tests/integration` for HTTP plus database. `asyncio_mode = "auto"`.
- Integration tests use a separate `<db>_test` database recreated each run (testcontainers or local infra).
- Add or update tests with every behaviour change: ranking factors, search query shape, store mixing, promotions, security headers, etc.
- Known flaky or environment-bound tests: `test_order_insights::test_fake_order_rejected_by_vendor`, `test_backups`, `test_email`, `test_errors::test_error_shapes`.
- Run: `make test`. Local scripts need `PYTHONPATH=.`.

## 9. Search and ranking rules

- PostgreSQL is the source of truth; the OpenSearch index is a projection under the alias `<prefix>-products`.
- Changing the mapping: bump `MAPPING_VERSION` in `search/index.py`, deploy, then run **Reindex** from the portal.
- Ranking must not override search text relevance; it multiplies the text score by `1 + in-stock boost + rank_score`.
- No hand-maintained synonym lists (decision: not maintainable); rely on stemming and fuzzy matching.
- Anything that changes storefront data should call the website revalidate hook (`core/website_cache.py`) with the matching tag.

## 10. Git and deploy etiquette

- Commit and push only when the owner asks. Never commit `.env*` files with secrets.
- Commit trailer: `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` for work done with Claude.
- Server commands are run by the owner. Deploy with `docker compose up -d --build api worker-sync beat` (never plain `docker compose up -d`; it starts the unused nginx). Add `worker-images` when image code changed.
- Keep `ORIO_ORDERS_ENABLED=false` until a test order is explicitly approved.
