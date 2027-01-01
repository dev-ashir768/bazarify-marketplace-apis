# Bazarify API: Tech Stack

Versions are the ones locked in `uv.lock` (read 2026-12-30) unless marked *declared*. Source of truth: `pyproject.toml`, `uv.lock`, `docker-compose.yml`, `docker/Dockerfile`.
Related: [ARCHITECTURE.md](ARCHITECTURE.md), [CODING_RULES.md](CODING_RULES.md), [API_REFERENCE.md](API_REFERENCE.md), [KNOWLEDGE_BASE.md](KNOWLEDGE_BASE.md).

## Runtime and framework

| Layer | Technology | Version |
|---|---|---|
| Language | Python | 3.12 (`requires-python >=3.12`, image `python:3.12-slim`) |
| Package manager | uv | 0.9.0 (pinned in the Dockerfile) |
| Web framework | FastAPI / Starlette | 0.165.0 / 1.10.0 |
| App server | Gunicorn with Uvicorn workers | 27.0.1 / 0.55.0 (`WEB_CONCURRENCY=4`) |
| Validation, settings | Pydantic / pydantic-settings | 2.14.4 / 2.16.3 |

## Data and messaging

| Layer | Technology | Version |
|---|---|---|
| Database | PostgreSQL (`pg_trgm` for title matching) | 16 |
| ORM, driver | SQLAlchemy (async) / asyncpg | 2.1.9 / 0.32.0 |
| Migrations | Alembic | 1.20.1 |
| Queue | Celery / Kombu | 5.7.0 / 5.7.0 |
| Cache, broker, rate-limit store | Redis server / redis-py | 7 / 8.2.0 |
| Search | OpenSearch server / opensearch-py (async) | 2.17.1 / 3.2.0 |

## Libraries

| Purpose | Library | Version |
|---|---|---|
| Image processing | Pillow | 13.0.0 |
| AI upscaler (EDSR x2) | opencv-contrib-python-headless (pinned `>=4.11,<5`) | 4.14.0.94 |
| Numeric | NumPy | 2.5.5 |
| Fuzzy matching | rapidfuzz | 3.14.7 |
| HTTP client | httpx | 0.29.0 |
| Retries | tenacity | 9.2.1 |
| JWT | PyJWT | 2.15.1 |
| Password hashing | argon2-cffi | 25.1.0 |
| Encryption (provider credentials) | cryptography (Fernet) | 51.0.0 |
| Rate limiting | slowapi (Redis backed) | 0.1.10 |
| Logging | structlog (JSON in production) | 26.1.0 |
| Email templates | Jinja2 | 3.1.6 |
| Forms upload | python-multipart | 0.0.34 (declared) |

## Tooling

| Purpose | Tool | Version |
|---|---|---|
| Tests | pytest / pytest-asyncio / pytest-cov | 9.2.0 / 1.5.0 / 7.1.0 |
| Lint, format | ruff | 0.17.6 |
| Type check | mypy (strict, pydantic plugin) | 2.4.1 |
| Test infra | testcontainers, aiosmtpd, pre-commit | 4.15.0, 1.4.6, 4.7.0 (declared minimums) |
| CI | GitHub Actions (`.github/workflows/ci.yml`) | |

## Infrastructure

| Item | Detail |
|---|---|
| Compose services | `api`, `worker-sync`, `worker-images`, `beat`, `migrate` (one-shot), `backup`, `postgres:16`, `redis:7`, `opensearchproject/opensearch:2.17.1`, `nginx` and `certbot` (not used in production) |
| Memory limits | api 2 GB, worker-sync 1.5 GB, worker-images 2.5 GB, OpenSearch 2 GB (1 GB heap) |
| Postgres | `max_connections=200` |
| Production host | One cPanel/Apache VPS (OpenVZ, no swap). Container port 8000 is published on `127.0.0.1:8003`; Apache proxies `api.bazarify.app` to it |
| Model file | `models/EDSR_x2.pb` (about 38 MB), downloaded in the Docker build and pinned by SHA-256 |

## Ports and URLs

| Where | Value |
|---|---|
| Local dev API | `http://localhost:8003` (`make dev`), docs at `/docs` |
| Local infra | Postgres 5432, Redis 6379, OpenSearch 9200 |
| Production | `https://api.bazarify.app/api/v1` |
