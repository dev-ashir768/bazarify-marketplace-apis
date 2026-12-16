"""Domain exceptions and their HTTP mapping. Services raise these, never HTTPException."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException


class AppError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(self, message: str = "") -> None:
        super().__init__(message)
        self.message = message or self.code


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"


class AuthenticationError(AppError):
    status_code = 401
    code = "unauthorized"


class PermissionDeniedError(AppError):
    status_code = 403
    code = "forbidden"


class ServiceUnavailableError(AppError):
    status_code = 503
    code = "service_unavailable"


HTTP_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    406: "not_acceptable",
    409: "conflict",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    503: "service_unavailable",
}
HTTP_MESSAGES = {404: "Not found", 405: "Method not allowed"}


def error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    fields: list[dict[str, str | None]] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """The one error shape every endpoint returns."""
    from app.core.request_context import current_request_id

    body: dict[str, Any] = {"code": code, "message": message, "request_id": current_request_id()}
    if fields is not None:
        body["fields"] = fields
    return JSONResponse(status_code=status_code, content={"error": body}, headers=headers)


def _field(err: dict[str, Any]) -> dict[str, str | None]:
    loc = [str(x) for x in err.get("loc", ())]
    where = loc[0] if loc else None  # body | query | path | header
    name = ".".join(loc[1:]) or None
    if err.get("type") == "json_invalid":
        name = None
    msg = str(err.get("msg", "Invalid value"))
    return {"field": name, "location": where, "message": msg.removeprefix("Value error, ")}


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        retry_after = getattr(exc, "retry_after", None)
        return error_response(
            exc.status_code,
            exc.code,
            exc.message,
            headers={"Retry-After": str(retry_after)} if retry_after else None,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        # The submitted values are deliberately not echoed back (passwords, personal data).
        fields = [_field(e) for e in exc.errors()]
        bad_json = any(f["field"] is None and f["location"] == "body" for f in fields)
        message = "Request body is not valid JSON" if bad_json else "Some fields are invalid"
        return error_response(422, "validation_error", message, fields=fields)

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = HTTP_CODES.get(exc.status_code, "error")
        detail = exc.detail if isinstance(exc.detail, str) else None
        if exc.status_code in HTTP_MESSAGES and detail in (None, "Not Found", "Method Not Allowed"):
            detail = HTTP_MESSAGES[exc.status_code]
        return error_response(
            exc.status_code,
            code,
            detail or code.replace("_", " ").capitalize(),
            headers=getattr(exc, "headers", None),
        )
