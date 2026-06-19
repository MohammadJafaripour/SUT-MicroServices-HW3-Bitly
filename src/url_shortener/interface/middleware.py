"""HTTP-protocol middleware and exception handlers for the URL Shortener.

Layers Requirement 8 concerns on top of the route definitions in
:mod:`url_shortener.interface.routes`:

* Reject requests that include a body (``POST`` / ``PUT`` / ``PATCH``)
  whose ``Content-Type`` header is missing or is not
  ``application/json`` -> HTTP **415** with the standard JSON error
  envelope (Req 8.8).
* Translate FastAPI's default 404 (undefined endpoint) and 405
  (unsupported method) responses into the standard
  ``{"error", "message"}`` envelope (Req 8.5, 8.6).
* Translate FastAPI's pydantic validation failures and unparseable JSON
  bodies into HTTP **400** with the same envelope (Req 8.7). The
  ``POST /links`` route already enforces JSON parsing inline because it
  must run URL validation before the 8 KB size cap; this module covers
  any other endpoint that relies on FastAPI's body parser.
* Provide a final-safety-net ``Exception`` handler that turns any
  unhandled error into HTTP **500** with the same envelope so the API
  never leaks an internal stack trace to the client.

Every response produced here is a :class:`fastapi.responses.JSONResponse`,
which sets ``Content-Type: application/json`` automatically (Req 8.2 /
8.3); the redirect endpoint (``GET /{short_code}``) is unaffected because
it short-circuits these handlers entirely.

Public API
----------

``apply_protocol_handlers(app)``
    Single entry point used by the application bootstrapper to wire all
    of the above onto a :class:`fastapi.FastAPI` instance.

``enforce_content_type(app)``
    Lower-level helper that registers only the Content-Type middleware,
    exposed so unit tests can exercise the 415 path in isolation.

References:
    Requirements: 8.2, 8.3, 8.5, 8.6, 8.7, 8.8
    Design: "Interface Layer (REST)" section
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

__all__ = ["apply_protocol_handlers", "enforce_content_type"]


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


_JSON_MEDIA_TYPE = "application/json"

# Methods that may carry a body and are therefore subject to the
# ``Content-Type: application/json`` check (Req 8.8). ``GET`` / ``HEAD`` /
# ``OPTIONS`` / ``DELETE`` are intentionally excluded so the redirect and
# analytics endpoints, plus method-not-allowed probes, are not affected.
_METHODS_WITH_BODY = frozenset({"POST", "PUT", "PATCH"})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _envelope(status_code: int, error: str, message: str) -> JSONResponse:
    """Build the standard ``{"error", "message"}`` JSON error envelope.

    Mirrors the helper of the same shape in
    :mod:`url_shortener.interface.routes` so the contract is identical
    whether a response originates from a route, this middleware, or an
    exception handler (Req 8.1, 8.2, 8.3).
    """

    return JSONResponse(
        status_code=status_code,
        content={"error": error, "message": message},
    )


def _content_type_is_json(value: str | None) -> bool:
    """Return ``True`` iff ``value`` declares the JSON media type.

    Accepts parameters such as ``application/json; charset=utf-8`` and is
    case-insensitive per RFC 9110 §8.3.1. ``None`` (header missing) and
    the empty string are both rejected so the caller can treat a missing
    Content-Type the same way as a non-JSON Content-Type (Req 8.8).
    """

    if not value:
        return False
    media = value.split(";", 1)[0].strip().lower()
    return media == _JSON_MEDIA_TYPE


def _request_has_body(request: Request) -> bool:
    """Return ``True`` iff the request claims to carry a body.

    A missing or zero ``Content-Length``, with no ``Transfer-Encoding:
    chunked``, is treated as "no body". This lets clients hit endpoints
    like ``POST /links/{short_code}/deactivate`` without sending a
    ``Content-Type`` header, matching Req 8.8's "*includes a body*"
    qualifier.
    """

    raw_length = request.headers.get("content-length")
    try:
        content_length = int(raw_length) if raw_length is not None else 0
    except ValueError:
        # A malformed Content-Length is treated as "no body" -- the
        # downstream parser will reject it on its own merits.
        content_length = 0

    transfer_encoding = request.headers.get("transfer-encoding", "").lower()
    return content_length > 0 or "chunked" in transfer_encoding


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------


def enforce_content_type(app: FastAPI) -> None:
    """Register the ``Content-Type: application/json`` middleware on ``app``.

    Per Req 8.8 a Command_API request that **includes a body** must declare
    ``Content-Type: application/json``; otherwise the server returns 415
    with the JSON error envelope. Methods that do not normally carry a
    body (``GET``, ``HEAD``, ``OPTIONS``, ``DELETE``) and bodyless
    requests (``Content-Length: 0`` / absent, no chunked encoding) are
    skipped so the redirect endpoint and an empty-body deactivate request
    both remain valid.

    The check runs ahead of the route stack and never touches the request
    body, so a malformed JSON payload still reaches the route's parser
    where it is mapped to HTTP 400 (Req 8.7).
    """

    @app.middleware("http")
    async def _enforce_content_type(request: Request, call_next: Any) -> Any:
        if request.method in _METHODS_WITH_BODY and _request_has_body(request):
            content_type = request.headers.get("content-type")
            if not _content_type_is_json(content_type):
                if content_type:
                    message = (
                        "Content-Type must be 'application/json'; got "
                        f"{content_type!r}."
                    )
                else:
                    message = (
                        "Content-Type header is required and must be "
                        "'application/json'."
                    )
                return _envelope(
                    status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                    "UnsupportedMediaType",
                    message,
                )

        return await call_next(request)


# ---------------------------------------------------------------------------
# Exception handlers
# ---------------------------------------------------------------------------


async def _http_exception_handler(
    _request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """Translate :class:`StarletteHTTPException` into the JSON envelope.

    Status-specific defaults (Req 8.5 / 8.6):

    * ``404`` -> ``"NotFound"`` -- "the requested endpoint does not exist"
    * ``405`` -> ``"MethodNotAllowed"`` -- "HTTP method is not allowed"

    Other status codes propagate with a generic ``"HTTPError"`` name and
    the exception's ``detail`` (string or JSON-encoded) as the message.
    Any headers attached to the exception (for example the ``Allow``
    header Starlette sets on a 405) are forwarded so clients still see
    the correct hints.
    """

    if exc.status_code == status.HTTP_404_NOT_FOUND:
        response = _envelope(
            status.HTTP_404_NOT_FOUND,
            "NotFound",
            "The requested endpoint does not exist.",
        )
    elif exc.status_code == status.HTTP_405_METHOD_NOT_ALLOWED:
        response = _envelope(
            status.HTTP_405_METHOD_NOT_ALLOWED,
            "MethodNotAllowed",
            "The HTTP method is not allowed for this endpoint.",
        )
    else:
        detail = exc.detail
        if not isinstance(detail, str):
            try:
                detail = json.dumps(detail)
            except (TypeError, ValueError):
                detail = str(detail)
        response = JSONResponse(
            status_code=exc.status_code,
            content={
                "error": "HTTPError",
                "message": detail or "Request failed.",
            },
        )

    # Forward exception-supplied headers (e.g. ``Allow`` on a 405).
    extra_headers = getattr(exc, "headers", None)
    if extra_headers:
        for header_name, header_value in extra_headers.items():
            response.headers[header_name] = header_value
    return response


async def _validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Map FastAPI's pydantic validation failures to the 400 envelope.

    Covers Req 8.7 for routes that delegate body parsing to FastAPI: a
    body declared as JSON but unparseable surfaces here as a
    :class:`RequestValidationError` with a ``"json_invalid"`` error type.
    The detailed pydantic error list is collapsed into a short,
    human-readable sentence so the response shape stays uniform.
    """

    errors = exc.errors()
    if errors:
        first = errors[0]
        # Drop the implicit ``body`` location prefix so the message reads
        # like ``long_url: field required`` rather than ``body.long_url: ...``.
        loc = ".".join(
            str(part) for part in first.get("loc", ()) if part != "body"
        )
        msg = first.get("msg", "Invalid request body.")
        error_type = first.get("type", "")

        # JSON-decode failures from Starlette / pydantic surface with a
        # ``json_invalid`` type; map them to the same ``InvalidJSON``
        # error name the create-link route uses for consistency (Req 8.7).
        if error_type.startswith("json_") or "json" in error_type.lower():
            return _envelope(
                status.HTTP_400_BAD_REQUEST,
                "InvalidJSON",
                f"Request body could not be parsed as JSON: {msg}",
            )

        message = f"{loc}: {msg}" if loc else msg
    else:
        message = "Invalid request body."

    return _envelope(
        status.HTTP_400_BAD_REQUEST,
        "InvalidRequest",
        message,
    )


async def _unhandled_exception_handler(
    _request: Request, exc: Exception
) -> JSONResponse:
    """Final safety net: any unhandled exception becomes a 500 envelope.

    Logged at ``exception`` level so the operator still gets the full
    stack trace, while the client receives only the generic envelope and
    never an internal traceback.
    """

    logger.exception("Unhandled exception in request handler", exc_info=exc)
    return _envelope(
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        "InternalServerError",
        "An unexpected error occurred while processing the request.",
    )


# ---------------------------------------------------------------------------
# Public composition entry point
# ---------------------------------------------------------------------------


def apply_protocol_handlers(app: FastAPI) -> None:
    """Wire HTTP-protocol concerns onto ``app``.

    Bundles:

    * Content-Type enforcement for POST / PUT / PATCH bodies (Req 8.8).
    * Unified error envelope for HTTP errors, including the customised
      404 / 405 messages (Req 8.5, 8.6).
    * 400 envelope for unparseable JSON and pydantic validation failures
      (Req 8.7).
    * Generic 500 envelope for any uncaught exception, so the API never
      leaks a stack trace.

    Calling this function once during application boot is sufficient.
    Callers may still register additional handlers afterwards to override
    any of the above for narrower exception classes.
    """

    enforce_content_type(app)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(
        RequestValidationError, _validation_exception_handler
    )
    app.add_exception_handler(Exception, _unhandled_exception_handler)
