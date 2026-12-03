"""Writes docs/openapi.json from the app (CI fails if it is out of date).

uv run python scripts/export_openapi.py          # write
uv run python scripts/export_openapi.py --check  # exit 1 if docs/openapi.json is stale
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # run as a plain script from anywhere

# Deterministic output, independent of the local .env (prefixes/URLs don't appear in the schema).
os.environ.setdefault("SECRET_KEY", "openapi-export")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@localhost:5432/db")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")

from app.main import create_app

TARGET = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"


def main() -> int:
    spec = json.dumps(create_app().openapi(), indent=2, sort_keys=True) + "\n"
    if "--check" in sys.argv:
        if not TARGET.exists() or TARGET.read_text() != spec:
            print("docs/openapi.json is out of date: run `make openapi` and commit it", file=sys.stderr)
            return 1
        print("docs/openapi.json is up to date")
        return 0
    TARGET.write_text(spec)
    print(f"wrote {TARGET} ({len(spec) // 1024} KB, {len(json.loads(spec)['paths'])} paths)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
