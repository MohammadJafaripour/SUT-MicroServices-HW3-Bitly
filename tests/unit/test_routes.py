"""Unit tests for REST routes and HTTP-protocol behaviour.

Covers the status-code mapping that :func:`build_router` performs for every
handler exception (400 / 404 / 409 / 410 / 413 / 500 / 503), the
HTTP-protocol concerns layered on by
:func:`apply_protocol_handlers` (415 on bad Content-Type, 400 on
unparseable JSON, 404 on undefined endpoints, 405 on unsupported methods),
and the 8 KB payload boundary on ``POST /links`` which is evaluated only
after the supplied URL has passed format validation.

The tests stub each of the four use-case handlers with a tiny class that
either returns a configured value or raises a configured exception. That
keeps the unit boundary of the interface layer narrow: only the routing,
exception mapping, and middleware behaviour are exercised here. Real
handlers, repositories, the event bus, and SQLite are left to integration
tests.

Validates: Requirements 1.5, 1.6, 8.2, 8.5, 8.6, 8.7, 8.8
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from url_shortener.application.create_link import ShortCodeGenerationError
from url_shortener.application.deactivate_link import (
    LinkNotFoundError as DeactivateLinkNotFoundError,
)
from url_shortener.application.get_analytics import (
    LinkNotFoundError as AnalyticsLinkNotFoundError,
)
from url_shortener.application.resolve_short_code import (
    LinkInactiveError,
    LinkNotFoundError as ResolveLinkNotFoundError,
)
from url_shortener.domain.link import LinkAlreadyInactiveError
from url_shortener.domain.value_objects import InvalidShortCodeError
from url_shortener.infrastructure.read_repository import ReadDbUnavailableError
from url_shortener.interface.middleware import apply_protocol_handlers
from url_shortener.interface.routes import MAX_CREATE_BODY_BYTES, build_router


# ---------------------------------------------------------------------------
# Stub handlers
# ---------------------------------------------------------------------------


class _StubHandler:
    """Base for the per-route stub handlers.

    Each subclass exposes the same ``handle`` signature its real
    counterpart does. The constructor accepts either a static ``result``
    that is returned from ``handle`` or an ``exc`` to raise. Tests that
    don't care about the per-call argument can ignore ``self.calls``.
    """

    def __init__(self, *, result: Any = None, exc: BaseException | None = None) -> None:
        self.result = result
        self.exc = exc
        self.calls: list[Any] = []


class StubCreateHandler(_StubHandler):
    async def handle(self, long_url: str) -> tuple[str, str]:
        self.calls.append(long_url)
        if self.exc is not None:
            raise self.exc
        return self.result  # type: ignore[return-value]


class StubDeactivateHandler(_StubHandler):
    async def handle(self, short_code: str) -> tuple[str, str, datetime]:
        self.calls.append(short_code)
        if self.exc is not None:
            raise self.exc
        return self.result  # type: ignore[return-value]


class StubResolveHandler(_StubHandler):
    async def handle(
        self,
        short_code: str,
        request_metadata: dict | None = None,
    ) -> tuple[str, bool]:
        self.calls.append((short_code, request_metadata))
        if self.exc is not None:
            raise self.exc
        return self.result  # type: ignore[return-value]


class StubAnalyticsHandler(_StubHandler):
    async def handle(self, short_code: str) -> dict[str, Any]:
        self.calls.append(short_code)
        if self.exc is not None:
            raise self.exc
        return self.result  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_app(
    create: StubCreateHandler | None = None,
    deactivate: StubDeactivateHandler | None = None,
    resolve: StubResolveHandler | None = None,
    analytics: StubAnalyticsHandler | None = None,
) -> tuple[FastAPI, dict[str, _StubHandler]]:
    """Compose a FastAPI app with the protocol middleware and stub router.

    Returns the app together with the handler dict so individual tests can
    inspect ``calls`` after the request completes.
    """

    create = create or StubCreateHandler()
    deactivate = deactivate or StubDeactivateHandler()
    resolve = resolve or StubResolveHandler()
    analytics = analytics or StubAnalyticsHandler()

    app = FastAPI()
    apply_protocol_handlers(app)
    app.include_router(
        build_router(
            create_handler=create,  # type: ignore[arg-type]
            deactivate_handler=deactivate,  # type: ignore[arg-type]
            resolve_handler=resolve,  # type: ignore[arg-type]
            analytics_handler=analytics,  # type: ignore[arg-type]
        )
    )
    handlers = {
        "create": create,
        "deactivate": deactivate,
        "resolve": resolve,
        "analytics": analytics,
    }
    return app, handlers


def _client(app: FastAPI) -> httpx.AsyncClient:
    """Return an :class:`httpx.AsyncClient` bound to the FastAPI app via ASGI.

    httpx 0.28 dropped the ``app=`` shortcut, so we go through
    :class:`httpx.ASGITransport` explicitly. ``follow_redirects`` is left
    at its default of ``False`` so the redirect tests can inspect the 302
    response without it being swallowed.
    """

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    )


_FIXED_NOW = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def _envelope_keys(body: dict[str, Any]) -> set[str]:
    """Keys that every error response must expose."""

    return set(body.keys())


# ---------------------------------------------------------------------------
# POST /links -- happy path and handler exceptions
# ---------------------------------------------------------------------------


class TestCreateLinkRoute:
    """``POST /links`` status mapping (Req 1.5, 1.6, 8.2)."""

    async def test_201_returns_short_code_and_url(self) -> None:
        create = StubCreateHandler(
            result=("abc1234", "https://short.example/abc1234"),
        )
        app, _ = _build_app(create=create)
        async with _client(app) as client:
            response = await client.post(
                "/links",
                json={"long_url": "https://example.com/foo"},
            )

        assert response.status_code == 201
        assert response.headers["content-type"].startswith("application/json")
        assert response.json() == {
            "short_code": "abc1234",
            "url": "https://short.example/abc1234",
        }
        assert create.calls == ["https://example.com/foo"]

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",  # empty
            "not-a-url",  # missing scheme
            "ftp://example.com",  # disallowed scheme
            "https://",  # missing host
        ],
    )
    async def test_400_invalid_long_url_short_circuits(
        self, bad_url: str
    ) -> None:
        # The stub is configured to raise if it's ever asked -- the route
        # must catch the malformed URL via :class:`LongURL` before the
        # handler is invoked (Req 1.5).
        create = StubCreateHandler(exc=AssertionError("must not be called"))
        app, _ = _build_app(create=create)
        async with _client(app) as client:
            response = await client.post("/links", json={"long_url": bad_url})

        assert response.status_code == 400
        body = response.json()
        assert body["error"] == "InvalidLongURL"
        assert "message" in body
        assert _envelope_keys(body) == {"error", "message"}
        assert create.calls == []

    async def test_400_invalid_json_body(self) -> None:
        # Truncated JSON body -- the route's inline parser must surface
        # this as 400 InvalidJSON rather than letting the request reach
        # the handler (Req 8.7).
        create = StubCreateHandler(exc=AssertionError("must not be called"))
        app, _ = _build_app(create=create)
        async with _client(app) as client:
            response = await client.post(
                "/links",
                content=b'{"long_url":',
                headers={"content-type": "application/json"},
            )

        assert response.status_code == 400
        body = response.json()
        assert body["error"] == "InvalidJSON"
        assert create.calls == []

    async def test_400_payload_must_be_json_object(self) -> None:
        # A JSON array is parseable but not a dict -- the handler must
        # never see it; the route returns 400 InvalidJSON instead.
        create = StubCreateHandler(exc=AssertionError("must not be called"))
        app, _ = _build_app(create=create)
        async with _client(app) as client:
            response = await client.post(
                "/links",
                content=b"[1, 2, 3]",
                headers={"content-type": "application/json"},
            )

        assert response.status_code == 400
        body = response.json()
        assert body["error"] == "InvalidJSON"
        assert create.calls == []

    async def test_413_when_body_over_8kb_with_valid_url(self) -> None:
        # Build a body that is unambiguously larger than 8 KB but whose
        # ``long_url`` field still passes :class:`LongURL` validation. The
        # 413 response only fires after URL validation succeeds (Req 1.6).
        create = StubCreateHandler(exc=AssertionError("must not be called"))
        app, _ = _build_app(create=create)
        padding = "x" * (MAX_CREATE_BODY_BYTES + 100)
        body = json.dumps(
            {"long_url": "https://example.com/foo", "padding": padding}
        ).encode("utf-8")
        assert len(body) > MAX_CREATE_BODY_BYTES

        async with _client(app) as client:
            response = await client.post(
                "/links",
                content=body,
                headers={"content-type": "application/json"},
            )

        assert response.status_code == 413
        body_json = response.json()
        assert body_json["error"] == "PayloadTooLarge"
        assert "8192" in body_json["message"] or "8 KB" in body_json["message"]
        assert create.calls == []

    async def test_400_when_body_over_8kb_with_invalid_url(self) -> None:
        # When the URL is invalid AND the body is oversized, format
        # validation runs first per Req 1.5 / 1.6 ordering. The route
        # therefore returns 400 InvalidLongURL, not 413.
        create = StubCreateHandler(exc=AssertionError("must not be called"))
        app, _ = _build_app(create=create)
        padding = "x" * (MAX_CREATE_BODY_BYTES + 100)
        body = json.dumps(
            {"long_url": "not-a-url", "padding": padding}
        ).encode("utf-8")
        assert len(body) > MAX_CREATE_BODY_BYTES

        async with _client(app) as client:
            response = await client.post(
                "/links",
                content=body,
                headers={"content-type": "application/json"},
            )

        assert response.status_code == 400
        assert response.json()["error"] == "InvalidLongURL"
        assert create.calls == []

    async def test_201_at_8kb_boundary_with_valid_url(self) -> None:
        # The cap is *exclusive* (``len(body) > MAX``); a body exactly
        # 8192 bytes long is still accepted. This pins down the boundary
        # behaviour from Req 1.6.
        create = StubCreateHandler(
            result=("boundary", "https://short.example/boundary"),
        )
        app, _ = _build_app(create=create)

        # Build a body whose length is *exactly* MAX_CREATE_BODY_BYTES.
        # The fixed prefix + closing brace contributes a known number of
        # bytes; padding fills the rest. ``json.dumps`` is avoided so the
        # exact length is computable.
        prefix = b'{"long_url":"https://example.com/foo","padding":"'
        suffix = b'"}'
        pad_len = MAX_CREATE_BODY_BYTES - len(prefix) - len(suffix)
        assert pad_len > 0
        body = prefix + (b"x" * pad_len) + suffix
        assert len(body) == MAX_CREATE_BODY_BYTES
        # Sanity: the body must still parse as JSON.
        json.loads(body)

        async with _client(app) as client:
            response = await client.post(
                "/links",
                content=body,
                headers={"content-type": "application/json"},
            )

        assert response.status_code == 201
        assert create.calls == ["https://example.com/foo"]

    async def test_500_short_code_generation_error(self) -> None:
        # Five consecutive collisions in the handler surface as 500
        # via :class:`ShortCodeGenerationError` (Req 1.3 mapping).
        create = StubCreateHandler(exc=ShortCodeGenerationError())
        app, _ = _build_app(create=create)
        async with _client(app) as client:
            response = await client.post(
                "/links",
                json={"long_url": "https://example.com/foo"},
            )

        assert response.status_code == 500
        body = response.json()
        assert body["error"] == "ShortCodeGenerationError"
        assert "5 attempts" in body["message"]


# ---------------------------------------------------------------------------
# POST /links/{short_code}/deactivate
# ---------------------------------------------------------------------------


class TestDeactivateLinkRoute:
    """``POST /links/{short_code}/deactivate`` status mapping (Req 2)."""

    async def test_200_happy_path(self) -> None:
        deactivate = StubDeactivateHandler(
            result=("abc1234", "inactive", _FIXED_NOW),
        )
        app, _ = _build_app(deactivate=deactivate)
        async with _client(app) as client:
            response = await client.post("/links/abc1234/deactivate")

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/json")
        body = response.json()
        assert body["short_code"] == "abc1234"
        assert body["status"] == "inactive"
        # The route formats the timestamp as the same UTC ISO-8601 form
        # the repositories use ("...Z", microsecond precision).
        assert body["deactivated_at"].endswith("Z")
        assert deactivate.calls == ["abc1234"]

    @pytest.mark.parametrize(
        "bad_code",
        [
            "short",  # < 7 chars
            "tooooolong11",  # > 10 chars
            "abc!234",  # invalid character
        ],
    )
    async def test_400_invalid_short_code_format(self, bad_code: str) -> None:
        deactivate = StubDeactivateHandler(
            exc=InvalidShortCodeError(f"bad: {bad_code}"),
        )
        app, _ = _build_app(deactivate=deactivate)
        async with _client(app) as client:
            response = await client.post(f"/links/{bad_code}/deactivate")

        assert response.status_code == 400
        assert response.json()["error"] == "InvalidShortCode"

    async def test_404_link_not_found(self) -> None:
        deactivate = StubDeactivateHandler(
            exc=DeactivateLinkNotFoundError("abc1234"),
        )
        app, _ = _build_app(deactivate=deactivate)
        async with _client(app) as client:
            response = await client.post("/links/abc1234/deactivate")

        assert response.status_code == 404
        body = response.json()
        assert body["error"] == "LinkNotFound"
        assert "abc1234" in body["message"]

    async def test_409_link_already_inactive(self) -> None:
        deactivate = StubDeactivateHandler(
            exc=LinkAlreadyInactiveError("link 'abc1234' is already inactive"),
        )
        app, _ = _build_app(deactivate=deactivate)
        async with _client(app) as client:
            response = await client.post("/links/abc1234/deactivate")

        assert response.status_code == 409
        assert response.json()["error"] == "LinkAlreadyInactive"

    async def test_empty_body_without_content_type_passes_middleware(
        self,
    ) -> None:
        # ``POST /links/{short_code}/deactivate`` doesn't require a body,
        # so a request with no body and no Content-Type must not be
        # rejected as 415 by the middleware (Req 8.8 only applies when a
        # body is present).
        deactivate = StubDeactivateHandler(
            result=("abc1234", "inactive", _FIXED_NOW),
        )
        app, _ = _build_app(deactivate=deactivate)
        async with _client(app) as client:
            response = await client.post("/links/abc1234/deactivate")

        assert response.status_code == 200
        assert deactivate.calls == ["abc1234"]


# ---------------------------------------------------------------------------
# GET /{short_code} -- redirect
# ---------------------------------------------------------------------------


class TestResolveShortCodeRoute:
    """``GET /{short_code}`` status mapping (Req 3)."""

    async def test_302_redirect_with_location_header(self) -> None:
        resolve = StubResolveHandler(
            result=("https://example.com/destination", True),
        )
        app, _ = _build_app(resolve=resolve)
        async with _client(app) as client:
            response = await client.get("/abc1234")

        assert response.status_code == 302
        assert response.headers["location"] == "https://example.com/destination"
        # Sanity: the resolve handler was driven with the path code.
        assert resolve.calls and resolve.calls[0][0] == "abc1234"

    async def test_400_invalid_short_code_format(self) -> None:
        # A short code that fails :class:`ShortCode` validation surfaces
        # as :class:`InvalidShortCodeError` from the handler, which the
        # route maps to HTTP 400 (Req 3.7). The catch-all route accepts
        # any single-segment path, so the format check lives in the
        # handler -- the stub raises here in lieu of running the real
        # :class:`ShortCode` validation path.
        resolve = StubResolveHandler(
            exc=InvalidShortCodeError("short_code length must be ..."),
        )
        app, _ = _build_app(resolve=resolve)
        async with _client(app) as client:
            response = await client.get("/abc1234")

        assert response.status_code == 400
        assert response.json()["error"] == "InvalidShortCode"

    async def test_404_link_not_found(self) -> None:
        resolve = StubResolveHandler(
            exc=ResolveLinkNotFoundError("abc1234"),
        )
        app, _ = _build_app(resolve=resolve)
        async with _client(app) as client:
            response = await client.get("/abc1234")

        assert response.status_code == 404
        body = response.json()
        assert body["error"] == "LinkNotFound"
        assert response.headers["content-type"].startswith("application/json")

    async def test_410_link_inactive(self) -> None:
        resolve = StubResolveHandler(exc=LinkInactiveError("abc1234"))
        app, _ = _build_app(resolve=resolve)
        async with _client(app) as client:
            response = await client.get("/abc1234")

        assert response.status_code == 410
        assert response.json()["error"] == "LinkInactive"

    async def test_503_read_db_unavailable(self) -> None:
        resolve = StubResolveHandler(
            exc=ReadDbUnavailableError("Read_DB query exceeded the 1-s timeout"),
        )
        app, _ = _build_app(resolve=resolve)
        async with _client(app) as client:
            response = await client.get("/abc1234")

        assert response.status_code == 503
        assert response.json()["error"] == "ServiceUnavailable"


# ---------------------------------------------------------------------------
# GET /links/{short_code}/analytics
# ---------------------------------------------------------------------------


class TestAnalyticsRoute:
    """``GET /links/{short_code}/analytics`` status mapping (Req 5)."""

    async def test_200_with_zero_clicks(self) -> None:
        analytics = StubAnalyticsHandler(
            result={
                "short_code": "abc1234",
                "long_url": "https://example.com/foo",
                "status": "active",
                "click_count": 0,
                "last_clicked_at": None,
            }
        )
        app, _ = _build_app(analytics=analytics)
        async with _client(app) as client:
            response = await client.get("/links/abc1234/analytics")

        assert response.status_code == 200
        body = response.json()
        assert body["short_code"] == "abc1234"
        assert body["long_url"] == "https://example.com/foo"
        assert body["status"] == "active"
        assert body["click_count"] == 0
        assert body["last_clicked_at"] is None

    async def test_200_with_clicks_and_iso_timestamp(self) -> None:
        analytics = StubAnalyticsHandler(
            result={
                "short_code": "abc1234",
                "long_url": "https://example.com/foo",
                "status": "active",
                "click_count": 7,
                "last_clicked_at": _FIXED_NOW,
            }
        )
        app, _ = _build_app(analytics=analytics)
        async with _client(app) as client:
            response = await client.get("/links/abc1234/analytics")

        assert response.status_code == 200
        body = response.json()
        assert body["click_count"] == 7
        # ISO-8601 with microsecond precision and ``Z`` suffix; matches
        # the format the repositories serialize.
        assert body["last_clicked_at"] == "2025-06-01T12:00:00.000000Z"

    async def test_400_invalid_short_code_format(self) -> None:
        analytics = StubAnalyticsHandler(
            exc=InvalidShortCodeError("short_code length must be ..."),
        )
        app, _ = _build_app(analytics=analytics)
        async with _client(app) as client:
            response = await client.get("/links/abc1234/analytics")

        assert response.status_code == 400
        assert response.json()["error"] == "InvalidShortCode"

    async def test_404_link_not_found(self) -> None:
        analytics = StubAnalyticsHandler(
            exc=AnalyticsLinkNotFoundError("abc1234"),
        )
        app, _ = _build_app(analytics=analytics)
        async with _client(app) as client:
            response = await client.get("/links/abc1234/analytics")

        assert response.status_code == 404
        assert response.json()["error"] == "LinkNotFound"

    async def test_503_read_db_unavailable(self) -> None:
        analytics = StubAnalyticsHandler(
            exc=ReadDbUnavailableError("Read_DB unavailable"),
        )
        app, _ = _build_app(analytics=analytics)
        async with _client(app) as client:
            response = await client.get("/links/abc1234/analytics")

        assert response.status_code == 503
        assert response.json()["error"] == "ServiceUnavailable"


# ---------------------------------------------------------------------------
# Protocol-level behaviour: 404, 405, 415
# ---------------------------------------------------------------------------


class TestProtocolHandlers:
    """Cross-cutting HTTP behaviour from :func:`apply_protocol_handlers`."""

    async def test_404_for_undefined_endpoint(self) -> None:
        # A multi-segment path that no route matches must surface as 404
        # with the JSON envelope (Req 8.5). ``/some/undefined/path`` is
        # safe because the catch-all redirect only matches single
        # segments.
        app, _ = _build_app()
        async with _client(app) as client:
            response = await client.get("/some/undefined/path")

        assert response.status_code == 404
        assert response.headers["content-type"].startswith("application/json")
        body = response.json()
        assert body["error"] == "NotFound"
        assert "endpoint" in body["message"].lower()

    async def test_405_for_unsupported_method_on_links(self) -> None:
        # ``PATCH /links`` -- ``/links`` is registered for POST only, so a
        # PATCH against it triggers Starlette's 405 which the handler
        # rewrites with the JSON envelope (Req 8.6). GET is not used here
        # because the catch-all ``GET /{short_code}`` would otherwise
        # match, which is exactly the routing behaviour the design relies
        # on so that a known short code "looks like" a path segment.
        app, _ = _build_app()
        async with _client(app) as client:
            response = await client.patch(
                "/links",
                content=b'{"long_url": "https://example.com/foo"}',
                headers={"content-type": "application/json"},
            )

        assert response.status_code == 405
        assert response.headers["content-type"].startswith("application/json")
        body = response.json()
        assert body["error"] == "MethodNotAllowed"
        # Starlette attaches ``Allow`` on a 405; the handler must forward it.
        assert "allow" in {k.lower() for k in response.headers.keys()}

    async def test_405_for_delete_on_deactivate_endpoint(self) -> None:
        # ``DELETE /links/abc1234/deactivate`` -- the deactivate route
        # only accepts POST, so any other verb must return 405.
        app, _ = _build_app()
        async with _client(app) as client:
            response = await client.delete("/links/abc1234/deactivate")

        assert response.status_code == 405
        assert response.json()["error"] == "MethodNotAllowed"

    async def test_415_when_content_type_missing_with_body(self) -> None:
        # POST with a body but no ``Content-Type`` header. The middleware
        # must short-circuit before the route runs (Req 8.8).
        create = StubCreateHandler(exc=AssertionError("must not be called"))
        app, _ = _build_app(create=create)
        async with _client(app) as client:
            response = await client.post(
                "/links",
                content=b'{"long_url": "https://example.com/foo"}',
            )

        assert response.status_code == 415
        body = response.json()
        assert body["error"] == "UnsupportedMediaType"
        assert create.calls == []

    async def test_415_when_content_type_is_text_plain(self) -> None:
        create = StubCreateHandler(exc=AssertionError("must not be called"))
        app, _ = _build_app(create=create)
        async with _client(app) as client:
            response = await client.post(
                "/links",
                content=b'{"long_url": "https://example.com/foo"}',
                headers={"content-type": "text/plain"},
            )

        assert response.status_code == 415
        assert response.json()["error"] == "UnsupportedMediaType"
        assert create.calls == []

    async def test_415_message_quotes_the_offending_content_type(self) -> None:
        # When the header is present but wrong, the envelope's message
        # must echo it back so the client can fix the request.
        create = StubCreateHandler(exc=AssertionError("must not be called"))
        app, _ = _build_app(create=create)
        async with _client(app) as client:
            response = await client.post(
                "/links",
                content=b"<xml/>",
                headers={"content-type": "application/xml"},
            )

        assert response.status_code == 415
        body = response.json()
        assert "application/xml" in body["message"]

    async def test_application_json_with_charset_is_accepted(self) -> None:
        # ``application/json; charset=utf-8`` must be accepted -- the
        # middleware looks at the media-type only, ignoring parameters.
        create = StubCreateHandler(
            result=("abc1234", "https://short.example/abc1234"),
        )
        app, _ = _build_app(create=create)
        async with _client(app) as client:
            response = await client.post(
                "/links",
                content=b'{"long_url": "https://example.com/foo"}',
                headers={"content-type": "application/json; charset=utf-8"},
            )

        assert response.status_code == 201
        assert create.calls == ["https://example.com/foo"]

    async def test_get_request_without_content_type_is_unaffected(self) -> None:
        # Read endpoints never carry a body and must not be subject to
        # the Content-Type check, even if a Content-Type header is
        # absent.
        analytics = StubAnalyticsHandler(
            result={
                "short_code": "abc1234",
                "long_url": "https://example.com/foo",
                "status": "active",
                "click_count": 0,
                "last_clicked_at": None,
            }
        )
        app, _ = _build_app(analytics=analytics)
        async with _client(app) as client:
            response = await client.get("/links/abc1234/analytics")

        assert response.status_code == 200

    async def test_all_non_redirect_responses_are_json(self) -> None:
        # Sweep through a representative set of non-redirect responses to
        # confirm the ``Content-Type: application/json`` invariant from
        # Req 8.2 / 8.3.
        create_ok = StubCreateHandler(
            result=("abc1234", "https://short.example/abc1234"),
        )
        analytics_ok = StubAnalyticsHandler(
            result={
                "short_code": "abc1234",
                "long_url": "https://example.com/foo",
                "status": "active",
                "click_count": 0,
                "last_clicked_at": None,
            }
        )
        app, _ = _build_app(create=create_ok, analytics=analytics_ok)
        async with _client(app) as client:
            checks = [
                # 201 from POST /links
                await client.post(
                    "/links",
                    json={"long_url": "https://example.com/foo"},
                ),
                # 400 from POST /links (invalid URL)
                await client.post(
                    "/links",
                    json={"long_url": "not-a-url"},
                ),
                # 200 from GET /links/{code}/analytics
                await client.get("/links/abc1234/analytics"),
                # 404 from undefined endpoint
                await client.get("/some/undefined/path"),
                # 405 from PATCH on /links (POST is the only registered
                # method on this static path; GET is captured by the
                # catch-all ``/{short_code}``).
                await client.patch(
                    "/links",
                    content=b'{"long_url": "https://example.com/foo"}',
                    headers={"content-type": "application/json"},
                ),
            ]

        for response in checks:
            assert response.headers["content-type"].startswith(
                "application/json"
            ), f"non-JSON content-type for {response.request.url}: {response.headers}"
