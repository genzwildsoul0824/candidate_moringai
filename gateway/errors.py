"""One error shape for the whole API:
{"error": {"code", "message", "details"}, "request_id"}
"""
import json

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from gateway.logs import request_id_var


class AsciiJSONResponse(JSONResponse):
    """Escapes non-ASCII text, so odd characters in tool output cannot break a response."""

    def render(self, content) -> bytes:
        return json.dumps(content, allow_nan=False, separators=(",", ":")).encode()


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None, headers=None,
                 **extra):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.details = details
        self.headers = headers
        self.filter_actions = []  # for the audit log, when a filter rejected the call
        self.extra = extra  # more top-level fields, such as call_id


def error_response(status: int, code: str, message: str, details=None, headers=None, /,
                   **extra) -> JSONResponse:
    # Positional-only (/), so extra may hold its own "status" field.
    return AsciiJSONResponse(
        {
            "error": {"code": code, "message": message, "details": details},
            "request_id": request_id_var.get(),
            **extra,
        },
        status_code=status,
        headers=headers,
    )


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def on_api_error(_: Request, e: ApiError):
        return error_response(e.status, e.code, e.message, e.details, e.headers, **e.extra)

    @app.exception_handler(RequestValidationError)
    async def on_bad_request(_: Request, e: RequestValidationError):
        # Leaves out the rejected value, which could be large or sensitive.
        details = [
            {"field": ".".join(str(p) for p in err["loc"]), "message": err["msg"]}
            for err in e.errors()
        ]
        return error_response(400, "invalid_request", "The request is malformed", details)

    @app.exception_handler(HTTPException)
    async def on_http_error(_: Request, e: HTTPException):
        return error_response(e.status_code, "http_error", str(e.detail))
