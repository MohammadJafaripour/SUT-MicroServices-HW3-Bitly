"""FastAPI routes for the URL Shortener interface layer.

This module exposes a :func:`build_router` factory that wires the four use
case handlers (create, deactivate, resolve, analytics) into a FastAPI
``APIRouter`` and maps every domain / application exception to the HTTP
status codes defined by the requirements. Every non-redirect response
shares a single error envelope ``{"error": "...", "message": "..."}`` so
clients can rely on a stable shape for failure reporting (Req 8.1, 8.2).

Status-code mapping (Requirements 1, 2, 3, 5, 8):

==================================================  ====  ========================================
Exception (raised by handler / value object)        HTTP  Source requirement
==================================================  ====  ========================================
``InvalidShortCodeError``                           400   2.6 / 3.7 / 5.5
``InvalidLongURLError``                             400   1.5
``LinkNotFoundError`` (deactivate / resolve / get)  404   2.4 / 3.4 / 5.3
``LinkAlreadyInactiveError``                        409   2.5
``LinkInactiveError`` (resolve)                     410   3.5
``ShortCodeGenerationError``                        500   1.3
``ReadDbUnavailableError``                          503   3.8 / 5.6
``POST /links`` body > 8 KB after URL is valid      413   1.6
==================================================  ====  ========================================

Route ordering: the redirect endpoint ``GET /{short_code}`` is registered
**last** so the more specific ``GET /links/{short_code}/analytics`` route
is matched first by the FastAPI router. Within the catch-all redirect, a
malformed ``short_code`` short-circuits with HTTP 400 from
:class:`InvalidShortCodeError` before any Read_DB lookup runs (Req 3.7).

The 8 KB cap on ``POST /links`` is evaluated **after** the URL format
check passes, in line with the explicit ordering rule from Requirement 1.6
("WITH a syntactically valid Long_URL ... 413"). A malformed body
therefore returns 400 even when it is also oversized.

Body parsing here is intentionally minimal: this module performs JSON
parsing inline so the create-link route can interleave URL validation and
the size cap without round-tripping through FastAPI's body parser. The
broader Content-Type / 405 / 404-for-undefined-endpoint behavior described
by Requirement 8 is layered in by the next task (5.2) at the application
level via custom exception handlers and middleware.

References:
    Requirements: 1.2, 1.5, 1.6, 2.3, 2.4, 2.5, 2.6, 3.1, 3.4, 3.5, 3.7,
                  3.8, 5.1, 5.3, 5.5, 5.6, 8.1, 8.2, 8.3, 8.4
    Design: "Interface Layer (REST)" section
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse, RedirectResponse

from url_shortener.application.create_link import (
    CreateLinkHandler,
    ShortCodeGenerationError,
)
from url_shortener.application.deactivate_link import (
    DeactivateLinkHandler,
    LinkNotFoundError as DeactivateLinkNotFoundError,
)
from url_shortener.application.get_analytics import (
    GetAnalyticsHandler,
    LinkNotFoundError as AnalyticsLinkNotFoundError,
)
from url_shortener.application.resolve_short_code import (
    LinkInactiveError,
    LinkNotFoundError as ResolveLinkNotFoundError,
    ResolveShortCodeHandler,
)
from url_shortener.domain.link import LinkAlreadyInactiveError
from url_shortener.domain.value_objects import (
    InvalidLongURLError,
    InvalidShortCodeError,
    LongURL,
)
from url_shortener.infrastructure.read_repository import ReadDbUnavailableError

from .openapi_docs import (
    CREATE_LINK_DOCS,
    DEACTIVATE_LINK_DOCS,
    GET_ANALYTICS_DOCS,
    RESOLVE_SHORT_CODE_DOCS,
)

__all__ = ["build_router", "MAX_CREATE_BODY_BYTES"]


logger = logging.getLogger(__name__)


# 8 KB cap on the create-link body (Requirement 1.6). Evaluated only after
# the supplied ``long_url`` passes :class:`LongURL` validation so a
# malformed payload still returns 400 rather than 413.
MAX_CREATE_BODY_BYTES: int = 8 * 1024


def _error_response(
    status_code: int,
    error_name: str,
    message: str,
) -> JSONResponse:
    """Build the standard error envelope used by every 4xx / 5xx response.

    The envelope shape ``{"error": "...", "message": "..."}`` is the single
    contract clients rely on for failure reporting (Req 8.1).
    """

    return JSONResponse(
        status_code=status_code,
        content={"error": error_name, "message": message},
    )


def _iso(dt: datetime) -> str:
    """Render a ``datetime`` as the same UTC ISO-8601 form used by the repos.

    Mirrors the ``_to_iso`` helper in the repository modules so that values
    flowing through the API have a single textual representation: UTC,
    microsecond precision, ``Z`` suffix.
    """

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _build_request_metadata(request: Request) -> dict[str, Any]:
    """Capture the request fields the redirect handler attaches to ``LinkClicked``.

    Kept narrow on purpose: only the headers / address fields that downstream
    analytics consumers explicitly need today. The dictionary is copied by
    :class:`ResolveShortCodeHandler` before it is stored on the event, so
    later mutations to the request do not leak into the bus.
    """

    client_host = request.client.host if request.client is not None else ""
    return {
        "user_agent": request.headers.get("user-agent", ""),
        "referer": request.headers.get("referer", ""),
        "client_host": client_host,
    }


def build_router(
    create_handler: CreateLinkHandler,
    deactivate_handler: DeactivateLinkHandler,
    resolve_handler: ResolveShortCodeHandler,
    analytics_handler: GetAnalyticsHandler,
) -> APIRouter:
    """Assemble an ``APIRouter`` bound to the four use-case handlers.

    The factory pattern keeps the router free of global state and avoids
    FastAPI's ``Depends`` machinery for objects whose lifetime is the
    process: each route closure references its handler directly. Wiring is
    therefore explicit at composition time (see ``app.py`` in task 6.1).
    """

    router = APIRouter()

    # --- Create link -----------------------------------------------------
    # ``response_model=None`` on every route disables FastAPI's attempt to
    # derive a Pydantic response model from the function's return type.
    # Each route owns its serialization (JSONResponse / RedirectResponse)
    # so model inference would only get in the way -- and would refuse the
    # ``JSONResponse | RedirectResponse`` union on the redirect route.
    @router.post(
        "/links",
        status_code=status.HTTP_201_CREATED,
        response_model=None,
        **CREATE_LINK_DOCS,
    )
    async def create_link(request: Request) -> JSONResponse:
        # Read the body manually so URL-format validation can run *before*
        # the 8 KB size check, matching the ordering required by Req 1.6.
        body_bytes = await request.body()

        # 1. Parse JSON. Empty body is treated as an empty object so the
        #    subsequent ``long_url`` validation produces the same 400 we
        #    would emit for ``{"long_url": ""}``. A genuinely unparseable
        #    body returns 400 here (Req 8.7); task 5.2 will also enforce
        #    the Content-Type rule from Req 8.8.
        if body_bytes:
            try:
                payload = json.loads(body_bytes)
            except json.JSONDecodeError as exc:
                return _error_response(
                    status.HTTP_400_BAD_REQUEST,
                    "InvalidJSON",
                    f"Request body could not be parsed as JSON: {exc.msg}",
                )
        else:
            payload = {}

        if not isinstance(payload, dict):
            return _error_response(
                status.HTTP_400_BAD_REQUEST,
                "InvalidJSON",
                "Request body must be a JSON object.",
            )

        long_url_value = payload.get("long_url", "")

        # 2. Validate the URL format first so a malformed payload returns
        #    400 even when it is also oversized (Req 1.5 / 1.6 ordering).
        try:
            LongURL(long_url_value)
        except InvalidLongURLError as exc:
            return _error_response(
                status.HTTP_400_BAD_REQUEST,
                "InvalidLongURL",
                str(exc),
            )

        # 3. URL is well-formed; now enforce the 8 KB body cap (Req 1.6).
        if len(body_bytes) > MAX_CREATE_BODY_BYTES:
            # 413 is referred to as both "Request Entity Too Large" and
            # "Content Too Large" depending on the Starlette version, so
            # use the integer literal to stay compatible across releases.
            return _error_response(
                413,
                "PayloadTooLarge",
                f"Request body exceeds {MAX_CREATE_BODY_BYTES} bytes.",
            )

        # 4. Drive the handler. ``InvalidLongURLError`` is repeated here
        #    only as a defensive catch -- the pre-validation above already
        #    blocks every malformed URL, but keeping the branch keeps the
        #    handler contract from leaking through if its validation rules
        #    ever drift.
        try:
            short_code, full_url = await create_handler.handle(long_url_value)
        except InvalidLongURLError as exc:  # pragma: no cover - defensive
            return _error_response(
                status.HTTP_400_BAD_REQUEST,
                "InvalidLongURL",
                str(exc),
            )
        except ShortCodeGenerationError as exc:
            return _error_response(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "ShortCodeGenerationError",
                str(exc),
            )

        return JSONResponse(
            status_code=status.HTTP_201_CREATED,
            content={"short_code": short_code, "url": full_url},
        )

    # --- Deactivate link -------------------------------------------------
    @router.post(
        "/links/{short_code}/deactivate",
        response_model=None,
        **DEACTIVATE_LINK_DOCS,
    )
    async def deactivate_link(short_code: str) -> JSONResponse:
        try:
            code, status_value, deactivated_at = await deactivate_handler.handle(
                short_code
            )
        except InvalidShortCodeError as exc:
            return _error_response(
                status.HTTP_400_BAD_REQUEST,
                "InvalidShortCode",
                str(exc),
            )
        except DeactivateLinkNotFoundError as exc:
            return _error_response(
                status.HTTP_404_NOT_FOUND,
                "LinkNotFound",
                str(exc),
            )
        except LinkAlreadyInactiveError as exc:
            return _error_response(
                status.HTTP_409_CONFLICT,
                "LinkAlreadyInactive",
                str(exc),
            )

        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "short_code": code,
                "status": status_value,
                "deactivated_at": _iso(deactivated_at),
            },
        )

    # --- Analytics view --------------------------------------------------
    @router.get(
        "/links/{short_code}/analytics",
        response_model=None,
        **GET_ANALYTICS_DOCS,
    )
    async def get_analytics(short_code: str) -> JSONResponse:
        try:
            payload = await analytics_handler.handle(short_code)
        except InvalidShortCodeError as exc:
            return _error_response(
                status.HTTP_400_BAD_REQUEST,
                "InvalidShortCode",
                str(exc),
            )
        except AnalyticsLinkNotFoundError as exc:
            return _error_response(
                status.HTTP_404_NOT_FOUND,
                "LinkNotFound",
                str(exc),
            )
        except ReadDbUnavailableError as exc:
            return _error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "ServiceUnavailable",
                str(exc),
            )

        last_clicked_at = payload["last_clicked_at"]
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "short_code": payload["short_code"],
                "long_url": payload["long_url"],
                "status": payload["status"],
                "click_count": payload["click_count"],
                "last_clicked_at": (
                    _iso(last_clicked_at) if last_clicked_at is not None else None
                ),
            },
        )

    # --- Resolve / redirect ----------------------------------------------
    # Registered last so more specific paths (``/links/...``) shadow this
    # catch-all when the FastAPI router walks its registration list.
    @router.get(
        "/{short_code}",
        response_model=None,
        **RESOLVE_SHORT_CODE_DOCS,
    )
    async def resolve_short_code(
        short_code: str, request: Request
    ) -> JSONResponse | RedirectResponse:
        try:
            long_url, _click_event_published = await resolve_handler.handle(
                short_code,
                request_metadata=_build_request_metadata(request),
            )
        except InvalidShortCodeError as exc:
            return _error_response(
                status.HTTP_400_BAD_REQUEST,
                "InvalidShortCode",
                str(exc),
            )
        except ResolveLinkNotFoundError as exc:
            return _error_response(
                status.HTTP_404_NOT_FOUND,
                "LinkNotFound",
                str(exc),
            )
        except LinkInactiveError as exc:
            return _error_response(
                status.HTTP_410_GONE,
                "LinkInactive",
                str(exc),
            )
        except ReadDbUnavailableError as exc:
            return _error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "ServiceUnavailable",
                str(exc),
            )

        # Per Requirement 3.3 the redirect is returned even when the click
        # event publish failed; the handler has already logged that case.
        return RedirectResponse(
            url=long_url,
            status_code=status.HTTP_302_FOUND,
        )

    return router
