.PHONY: infra dev worker migrate migration test lint fmt openapi seed

infra:      ## start local postgres/redis/opensearch
	docker compose --env-file .env -f docker/docker-compose.dev.yml up -d
dev:        ## run API with reload
	uv run uvicorn app.main:app --reload
worker:
	uv run celery -A app.workers.celery_app worker -Q default,sync,images,search -l info
migrate:
	uv run alembic upgrade head
migration:  ## make migration m="message"
	uv run alembic revision --autogenerate -m "$(m)"
test:
	uv run pytest
lint:
	uv run ruff check . && uv run ruff format --check . && uv run mypy app
fmt:
	uv run ruff check --fix . && uv run ruff format .
openapi:    ## regenerate docs/openapi.json (commit it)
	uv run python scripts/export_openapi.py
seed:       ## local demo data: 3 mock vendors + ~40 orders (never in production)
	PYTHONPATH=. uv run python scripts/seed_demo.py
