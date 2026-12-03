"""OpenAPI tweaks: document our single error shape instead of FastAPI's default 422 body."""

from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

ERROR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["error"],
    "properties": {
        "error": {
            "type": "object",
            "required": ["code", "message", "request_id"],
            "properties": {
                "code": {"type": "string", "examples": ["validation_error", "not_found", "forbidden"]},
                "message": {"type": "string"},
                "request_id": {"type": ["string", "null"]},
                "fields": {
                    "type": "array",
                    "description": "422 only: one entry per invalid field",
                    "items": {
                        "type": "object",
                        "properties": {
                            "field": {"type": ["string", "null"], "examples": ["customer.phone"]},
                            "location": {"type": ["string", "null"], "examples": ["body", "query"]},
                            "message": {"type": "string"},
                        },
                    },
                },
            },
        }
    },
}
REF = {"$ref": "#/components/schemas/ErrorResponse"}


def install(app: FastAPI) -> None:
    def openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title, version=app.version, description=app.description, routes=app.routes
        )
        comps = schema.setdefault("components", {}).setdefault("schemas", {})
        comps.pop("HTTPValidationError", None)
        comps.pop("ValidationError", None)
        comps["ErrorResponse"] = ERROR_SCHEMA
        for path in schema.get("paths", {}).values():
            for op in path.values():
                responses = op.setdefault("responses", {})
                if "422" in responses:
                    responses["422"] = {
                        "description": "Validation error",
                        "content": {"application/json": {"schema": REF}},
                    }
                responses.setdefault(
                    "default",
                    {"description": "Error (any 4xx/5xx)", "content": {"application/json": {"schema": REF}}},
                )
        app.openapi_schema = schema
        return schema

    app.openapi = openapi  # type: ignore[method-assign]
