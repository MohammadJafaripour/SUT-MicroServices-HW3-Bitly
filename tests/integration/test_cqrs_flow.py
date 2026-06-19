"""End-to-end integration tests for the URL Shortener's CQRS flow.

Exercises the full FastAPI app composed by
:func:`url_shortener.app.create_app` against temporary SQLite files. Each
test drives the public REST API via :class:`httpx.AsyncClient` (over an
ASGI transport with the lifespan started, see :mod:`conftest`) and asserts
on the observable behaviour: HTTP status codes, response payloads, and the
state visible through the analytics endpoint.

The suite covers the four scenarios called out by task 6.2:

* Create -> resolve (302) -> analytics (count = 1) with a polling wait
  bounded by the 5s eventual-consistency budget.
* Deactivate -> resolve returns 410 -> analytics still shows historical
  data (preserves ``long_url`` and ``click_count``).
* Click projection idempotency: replay the same ``LinkClicked`` event
  twice and verify the analytics counter increments only once.
* Error flows: 400 invalid format, 404 unknown code, 409 already inactive,
  410 inactive on resolve, 415 missing/wrong Content-Type, 400 unparseable
  JSON, 404 undefined endpoint, 405 unsupported method.

References:
    Requirements: 1.1, 1.2, 1.4, 2.1, 2.3, 2.4, 2.5, 2.7, 3.1, 3.2, 3.4,
                  3.5, 4.1, 4.6, 4.8, 5.1, 5.3, 5.4, 8.5, 8.6, 8.7, 8.8,
                  9.1, 9.2, 9.6
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from url_shortener.domain.events import LinkClicked

from .conftest import drain_event_bus, wait_for


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _create_link(client: httpx.AsyncClient, long_url: str) -> dict:
    """POST /links and return the parsed 201 payload.

    Raises :class:`AssertionError` if the response is not 201 so callers do
    not have to guard against partial setup failures.
    """

    response = await client.post("/links", json={"long_url": long_url})
    assert response.status_code == 201, (
        f"unexpected status {response.status_code}: {response.text!r}"
    )
    payload = response.json()
    assert "short_code" in payload and "url" in payload
    return payload


async def _wait_for_link_view(
    client: httpx.AsyncClient, short_code: str
) -> None:
    """Block until the analytics endpoint reports the link as known.

    The ``link_view`` row only appears in the Read_DB after the projector
    consumes the ``LinkCreated`` event, so the analytics endpoint returns
    404 between the ``POST /links`` commit and the projection arriving.
    Polling here matches the design's eventual-consistency budget
    (Requirements 1.4, 9.1).
    """

    async def _projected() -> bool:
        response = await client.get(f"/links/{short_code}/analytics")
        return response.status_code == 200

    await wait_for(_projected, description=f"link_view for {short_code!r}")


async def _wait_for_click_count(
    client: httpx.AsyncClient,
    short_code: str,
    *,
    expected: int,
) -> dict:
    """Block until the analytics endpoint reports ``click_count == expected``.

    Returns the final analytics payload so the caller can perform further
    assertions (last_clicked_at, status, long_url) without re-issuing the
    request. Bounded by the same 5-second projection budget.
    """

    async def _at_expected_count() -> bool:
        response = await client.get(f"/links/{short_code}/analytics")
        return (
            response.status_code == 200
            and response.json().get("click_count") == expected
        )

    await wait_for(
        _at_expected_count,
        description=f"click_count == {expected} for {short_code!r}",
    )

    final = await client.get(f"/links/{short_code}/analytics")
    return final.json()


# ---------------------------------------------------------------------------
# 1. Create -> resolve (302) -> analytics (count = 1)
# ---------------------------------------------------------------------------


class TestCreateResolveAnalyticsFlow:
    """End-to-end happy path for Requirements 1, 3, 5, 9."""

    async def test_create_then_resolve_redirects_then_analytics_shows_one_click(
        self, client: httpx.AsyncClient
    ) -> None:
        # 1. Create the short link. The 201 response carries both the raw
        #    short_code and the fully-qualified URL stitched together with
        #    the ``base_url`` configured at app construction time
        #    (Requirements 1.1, 1.2).
        long_url = "https://example.com/foo?bar=baz"
        created = await _create_link(client, long_url)
        short_code = created["short_code"]
        assert 7 <= len(short_code) <= 10
        assert created["url"] == f"https://short.example/{short_code}"

        # 2. Wait for the projector to materialise the link in the Read_DB.
        #    Requirement 1.4 / 9.1: the Read_DB converges within 5 seconds
        #    of the Write_DB commit.
        await _wait_for_link_view(client, short_code)

        # Before any redirect, the analytics row exists with zero clicks
        # (Requirement 5.4: missing analytics implies count=0,
        # last_clicked_at=null).
        zero = await client.get(f"/links/{short_code}/analytics")
        assert zero.status_code == 200
        zero_body = zero.json()
        assert zero_body["click_count"] == 0
        assert zero_body["last_clicked_at"] is None
        assert zero_body["status"] == "active"
        assert zero_body["long_url"] == long_url

        # 3. Resolve the short code via the redirect endpoint. The redirect
        #    must come back as 302 with the original ``long_url`` in the
        #    ``Location`` header (Requirement 3.1). ``follow_redirects`` is
        #    disabled by the test fixture so we observe the 302 directly.
        redirect = await client.get(f"/{short_code}")
        assert redirect.status_code == 302
        assert redirect.headers["location"] == long_url

        # 4. Poll until the click projection arrives in the Read_DB. Per
        #    Requirements 3.2 / 4.1 / 9.1, the LinkClicked event published
        #    by the redirect handler must increment the analytics counter
        #    within the eventual-consistency budget.
        analytics = await _wait_for_click_count(
            client, short_code, expected=1
        )

        # 5. Final state checks. ``last_clicked_at`` should now be
        #    populated (Requirement 4.2 / 4.6: MAX(last_clicked_at,
        #    occurred_at)) and the link must remain active.
        assert analytics["short_code"] == short_code
        assert analytics["long_url"] == long_url
        assert analytics["status"] == "active"
        assert analytics["click_count"] == 1
        assert analytics["last_clicked_at"] is not None

    async def test_two_redirects_increment_count_to_two(
        self, client: httpx.AsyncClient
    ) -> None:
        # Two distinct redirects produce two distinct ``LinkClicked``
        # events (each with a fresh ``event_id``), so the projector applies
        # both -- the idempotency dedupe is keyed on ``event_id``, not on
        # short_code (Requirement 4.6).
        created = await _create_link(client, "https://example.com/twice")
        short_code = created["short_code"]
        await _wait_for_link_view(client, short_code)

        first = await client.get(f"/{short_code}")
        assert first.status_code == 302
        second = await client.get(f"/{short_code}")
        assert second.status_code == 302

        analytics = await _wait_for_click_count(
            client, short_code, expected=2
        )
        assert analytics["click_count"] == 2


# ---------------------------------------------------------------------------
# 2. Deactivate flow: 410 on resolve, analytics preserved
# ---------------------------------------------------------------------------


class TestDeactivateFlow:
    """Deactivation preserves history and gates the redirect (Req 2, 3.5)."""

    async def test_deactivate_then_resolve_returns_410_and_preserves_history(
        self, client: httpx.AsyncClient
    ) -> None:
        # Build a link, click it once, then deactivate it. Both the
        # historical click_count and the original long_url must survive
        # the lifecycle change (Requirement 2.7).
        long_url = "https://example.com/will-deactivate"
        created = await _create_link(client, long_url)
        short_code = created["short_code"]
        await _wait_for_link_view(client, short_code)

        first = await client.get(f"/{short_code}")
        assert first.status_code == 302
        # Wait for the click to project so we can later confirm it
        # survived deactivation.
        before_deactivate = await _wait_for_click_count(
            client, short_code, expected=1
        )
        original_created_at = None  # not exposed via the public API
        original_last_clicked = before_deactivate["last_clicked_at"]
        assert original_last_clicked is not None

        # Deactivate. The 200 response carries the new status and a
        # deactivation timestamp (Requirement 2.3).
        deactivate = await client.post(f"/links/{short_code}/deactivate")
        assert deactivate.status_code == 200
        deactivate_body = deactivate.json()
        assert deactivate_body["short_code"] == short_code
        assert deactivate_body["status"] == "inactive"
        assert deactivate_body["deactivated_at"]  # non-empty ISO-8601 string

        # The Read_DB must converge to the inactive state within the
        # eventual-consistency budget (Requirements 2.2, 9.2). Once it has,
        # ``GET /{short_code}`` MUST return 410 Gone (Requirement 3.5).
        async def _resolve_returns_410() -> bool:
            response = await client.get(f"/{short_code}")
            return response.status_code == 410

        await wait_for(
            _resolve_returns_410,
            description="resolve to return 410 after deactivate",
        )

        gone = await client.get(f"/{short_code}")
        assert gone.status_code == 410
        body = gone.json()
        assert body["error"] == "LinkInactive"

        # Analytics must still report the historical state: same long_url,
        # same click_count, same last_clicked_at -- the deactivation
        # transition does not erase prior projections (Requirement 2.7).
        async def _analytics_inactive() -> bool:
            response = await client.get(f"/links/{short_code}/analytics")
            return (
                response.status_code == 200
                and response.json().get("status") == "inactive"
            )

        await wait_for(
            _analytics_inactive,
            description="analytics status to flip to 'inactive'",
        )

        analytics = await client.get(f"/links/{short_code}/analytics")
        assert analytics.status_code == 200
        body = analytics.json()
        assert body["short_code"] == short_code
        assert body["long_url"] == long_url
        assert body["status"] == "inactive"
        assert body["click_count"] == 1
        assert body["last_clicked_at"] == original_last_clicked

        # And -- bonus check -- a second deactivate against the same code
        # is a 409 Conflict (Requirement 2.5). This collapses the
        # "deactivate flow" and the "409 already inactive" error case into
        # one cohesive scenario.
        again = await client.post(f"/links/{short_code}/deactivate")
        assert again.status_code == 409
        assert again.json()["error"] == "LinkAlreadyInactive"


# ---------------------------------------------------------------------------
# 3. Click projection idempotency: same LinkClicked event replayed twice
# ---------------------------------------------------------------------------


class TestClickProjectionIdempotency:
    """Same ``LinkClicked.event_id`` applied twice must increment once.

    Requirements 4.8 / 9.6 mandate that an event delivered with an
    already-projected ``event_id`` MUST be discarded without modifying the
    Read_DB. The HTTP layer alone cannot exercise this directly because
    every redirect produces a fresh ``event_id``; the test therefore
    publishes the same event object twice via the in-process event bus
    exposed on ``app.state``.
    """

    async def test_replay_of_same_link_clicked_event_increments_once(
        self,
        app: FastAPI,
        client: httpx.AsyncClient,
    ) -> None:
        # 1. Set up a link and wait for projection so the read model knows
        #    about it.
        created = await _create_link(client, "https://example.com/replay")
        short_code = created["short_code"]
        await _wait_for_link_view(client, short_code)

        # 2. Build a single LinkClicked event. Reusing this same instance
        #    for both publishes means the projector sees the same
        #    ``event_id`` twice -- the dedupe path in
        #    :meth:`ReadRepository.increment_click` (the
        #    ``processed_events`` table) is the single piece of state that
        #    must keep the count from advancing on the second delivery.
        event = LinkClicked(
            event_id=uuid4(),
            occurred_at=datetime.now(tz=timezone.utc),
            short_code=short_code,
            request_metadata={"client_host": "127.0.0.1"},
        )

        # 3. Publish twice and wait for the projector to fully drain the
        #    queue. ``drain_event_bus`` joins the underlying
        #    :class:`asyncio.Queue` -- by the time it returns, both events
        #    have been task_done'd and the projector is blocking on the
        #    next ``get()``.
        bus = app.state.event_bus
        await bus.publish(event)
        await bus.publish(event)
        await drain_event_bus(app)

        # 4. The analytics endpoint must show exactly one click. A
        #    ``click_count`` of 2 here would mean the dedupe was bypassed;
        #    a ``click_count`` of 0 would mean the first publish never
        #    applied (which would also break the happy-path test).
        analytics = await client.get(f"/links/{short_code}/analytics")
        assert analytics.status_code == 200
        body = analytics.json()
        assert body["click_count"] == 1, (
            "duplicate event_id replay should not advance click_count"
        )
        assert body["last_clicked_at"] is not None

        # 5. A subsequent real redirect (with a fresh ``event_id``) MUST
        #    still advance the counter -- the dedupe table must not be
        #    poisoning otherwise-valid future clicks.
        redirect = await client.get(f"/{short_code}")
        assert redirect.status_code == 302
        after = await _wait_for_click_count(client, short_code, expected=2)
        assert after["click_count"] == 2


# ---------------------------------------------------------------------------
# 4. Error flows
# ---------------------------------------------------------------------------


class TestErrorFlows:
    """4xx mappings exercised end-to-end against the full app."""

    @pytest.mark.parametrize(
        "bad_code",
        [
            "short",  # < 7 characters
            "way-tooooooo-long-12345",  # > 10 characters
            "abc!def",  # invalid character
        ],
    )
    async def test_400_invalid_short_code_format_on_resolve(
        self, client: httpx.AsyncClient, bad_code: str
    ) -> None:
        # Per Requirement 3.7 a malformed short_code must short-circuit
        # with 400 *without* touching the Read_DB. Routing the request via
        # the public client confirms that the path goes through the
        # interface layer's exception mapping.
        response = await client.get(f"/{bad_code}")
        assert response.status_code == 400
        body = response.json()
        assert body["error"] == "InvalidShortCode"
        assert response.headers["content-type"].startswith("application/json")

    @pytest.mark.parametrize(
        "bad_code",
        ["short", "abc!def", "way-tooooooo-long-12345"],
    )
    async def test_400_invalid_short_code_format_on_analytics(
        self, client: httpx.AsyncClient, bad_code: str
    ) -> None:
        response = await client.get(f"/links/{bad_code}/analytics")
        assert response.status_code == 400
        assert response.json()["error"] == "InvalidShortCode"

    async def test_400_invalid_long_url_on_create(
        self, client: httpx.AsyncClient
    ) -> None:
        # ``not-a-url`` has no scheme; ``LongURL`` rejects it before any
        # Write_DB lookup happens (Requirement 1.5).
        response = await client.post(
            "/links", json={"long_url": "not-a-url"}
        )
        assert response.status_code == 400
        assert response.json()["error"] == "InvalidLongURL"

    async def test_404_resolve_unknown_short_code(
        self, client: httpx.AsyncClient
    ) -> None:
        # ``XXXXXXX`` has the correct format but no row exists in the
        # Read_DB, so the resolve path returns 404 (Requirement 3.4).
        response = await client.get("/XXXXXXX")
        assert response.status_code == 404
        body = response.json()
        assert body["error"] == "LinkNotFound"

    async def test_404_analytics_unknown_short_code(
        self, client: httpx.AsyncClient
    ) -> None:
        response = await client.get("/links/XXXXXXX/analytics")
        assert response.status_code == 404
        assert response.json()["error"] == "LinkNotFound"

    async def test_404_deactivate_unknown_short_code(
        self, client: httpx.AsyncClient
    ) -> None:
        # Deactivating a code that never existed must not modify the
        # Write_DB (Requirement 2.4). We can only assert on the response
        # code here; the no-op write guarantee is covered by unit tests.
        response = await client.post("/links/XXXXXXX/deactivate")
        assert response.status_code == 404
        assert response.json()["error"] == "LinkNotFound"

    async def test_409_deactivate_already_inactive(
        self, client: httpx.AsyncClient
    ) -> None:
        # Build, deactivate, deactivate again. The second call must return
        # 409 Conflict (Requirement 2.5). The projector lag is irrelevant
        # here because the Write_DB is the source of truth for the 409
        # detection.
        created = await _create_link(client, "https://example.com/conflict")
        short_code = created["short_code"]
        first = await client.post(f"/links/{short_code}/deactivate")
        assert first.status_code == 200

        second = await client.post(f"/links/{short_code}/deactivate")
        assert second.status_code == 409
        body = second.json()
        assert body["error"] == "LinkAlreadyInactive"

    async def test_410_resolve_inactive_link(
        self, client: httpx.AsyncClient
    ) -> None:
        # Create + deactivate, then wait for the inactive status to reach
        # the Read_DB before asserting on the redirect (Requirement 3.5).
        created = await _create_link(client, "https://example.com/gone")
        short_code = created["short_code"]
        await _wait_for_link_view(client, short_code)

        deactivate = await client.post(f"/links/{short_code}/deactivate")
        assert deactivate.status_code == 200

        async def _resolve_410() -> bool:
            response = await client.get(f"/{short_code}")
            return response.status_code == 410

        await wait_for(_resolve_410, description="resolve to return 410")

    async def test_415_when_create_body_has_no_content_type(
        self, client: httpx.AsyncClient
    ) -> None:
        # POST /links with a body but no Content-Type header. The
        # protocol middleware MUST reject this with 415 (Requirement 8.8)
        # before the request reaches the route handler.
        response = await client.post(
            "/links",
            content=b'{"long_url": "https://example.com/x"}',
        )
        assert response.status_code == 415
        body = response.json()
        assert body["error"] == "UnsupportedMediaType"

    async def test_415_when_create_body_has_wrong_content_type(
        self, client: httpx.AsyncClient
    ) -> None:
        response = await client.post(
            "/links",
            content=b'{"long_url": "https://example.com/x"}',
            headers={"content-type": "text/plain"},
        )
        assert response.status_code == 415
        assert response.json()["error"] == "UnsupportedMediaType"

    async def test_400_when_body_is_unparseable_json(
        self, client: httpx.AsyncClient
    ) -> None:
        # Truncated JSON declared as ``application/json`` -- the route's
        # inline parser surfaces this as 400 InvalidJSON (Requirement 8.7).
        response = await client.post(
            "/links",
            content=b'{"long_url":',
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 400
        assert response.json()["error"] == "InvalidJSON"

    async def test_404_undefined_endpoint(
        self, client: httpx.AsyncClient
    ) -> None:
        # A multi-segment path that no route matches. The catch-all
        # ``GET /{short_code}`` only matches single segments, so this
        # surfaces as the protocol-level 404 from
        # :func:`apply_protocol_handlers` (Requirement 8.5).
        response = await client.get("/some/undefined/path")
        assert response.status_code == 404
        assert response.json()["error"] == "NotFound"

    async def test_405_unsupported_method_on_links(
        self, client: httpx.AsyncClient
    ) -> None:
        # PATCH /links is not a registered route -- POST is. Starlette's
        # 405 handler is rewritten by ``apply_protocol_handlers`` into the
        # JSON envelope (Requirement 8.6). The ``Allow`` header is also
        # forwarded so clients can discover the supported methods.
        response = await client.patch(
            "/links",
            content=b'{"long_url": "https://example.com/x"}',
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 405
        assert response.json()["error"] == "MethodNotAllowed"
        assert "allow" in {k.lower() for k in response.headers.keys()}
