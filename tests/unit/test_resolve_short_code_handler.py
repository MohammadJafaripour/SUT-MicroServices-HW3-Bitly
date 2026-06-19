"""Unit tests for :class:`ResolveShortCodeHandler`.

The handler is the use-case behind ``GET /{short_code}``. These tests
exercise the five behaviours called out by the design and Requirement 3:

* Bad short_code format short-circuits before any Read_DB lookup
  (Req 3.7).
* Missing ``link_view`` row → :class:`LinkNotFoundError` (HTTP 404, Req 3.4).
* Inactive ``link_view`` row → :class:`LinkInactiveError` (HTTP 410, Req 3.5).
* Successful redirect publishes a :class:`LinkClicked` event and returns
  ``(long_url, True)`` (Req 3.1, 3.2).
* A publish failure (timeout returning ``False`` *or* an unexpected
  exception) MUST NOT prevent the redirect from being returned
  (Req 3.3).

Validates: Requirements 3.1, 3.2, 3.3, 3.4, 3.5, 3.7
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from url_shortener.application.resolve_short_code import (
    LinkInactiveError,
    LinkNotFoundError,
    ResolveShortCodeHandler,
)
from url_shortener.domain.events import DomainEvent, LinkClicked
from url_shortener.domain.value_objects import (
    InvalidShortCodeError,
    LinkStatus,
)
from url_shortener.infrastructure.clock import Clock
from url_shortener.infrastructure.event_bus import EventBus
from url_shortener.infrastructure.read_repository import LinkView


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class FixedClock(Clock):
    def __init__(self, instant: datetime) -> None:
        self._instant = instant

    def now(self) -> datetime:
        return self._instant


class TripwireReadRepo:
    """Read repo stub that fails the test if any method is invoked.

    Used on the bad-format path to verify the handler short-circuits before
    touching the Read_DB (Req 3.7).
    """

    async def find_link_view(self, code):  # pragma: no cover - asserted not called
        raise AssertionError(
            "find_link_view must not be called for invalid short_code format"
        )


class StaticReadRepo:
    """Returns a single configured ``LinkView`` (or ``None``) for any code."""

    def __init__(self, view: LinkView | None) -> None:
        self._view = view
        self.calls: list[str] = []

    async def find_link_view(self, code) -> LinkView | None:
        # Coerce both ``ShortCode`` and ``str`` keys consistently.
        self.calls.append(str(code))
        return self._view


class RecordingEventBus:
    """Records every event passed to ``await_publish``.

    Mirrors the surface the handler uses (``await_publish(event, timeout)``)
    so we can assert exactly what was emitted without exercising the real
    queue.
    """

    def __init__(self, *, return_value: bool = True) -> None:
        self._return_value = return_value
        self.published: list[DomainEvent] = []

    async def await_publish(self, event: DomainEvent, timeout: float) -> bool:
        self.published.append(event)
        return self._return_value


class TimeoutEventBus:
    """``await_publish`` always reports timeout (returns ``False``).

    Equivalent to the production behaviour when the bus drops an event
    after the 2-second budget. The handler must still return the redirect
    (Req 3.3) and surface ``click_event_published == False``.
    """

    def __init__(self) -> None:
        self.published: list[DomainEvent] = []

    async def await_publish(self, event: DomainEvent, timeout: float) -> bool:
        self.published.append(event)
        return False


class ExceptionEventBus:
    """``await_publish`` always raises.

    Covers the second branch of Req 3.3: any unexpected bus failure during
    publish must not leak to the caller. The handler swallows the error,
    logs it, and still returns the redirect with ``click_event_published``
    set to ``False``.
    """

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def await_publish(self, event: DomainEvent, timeout: float) -> bool:
        raise self._exc


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


_NOW = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
_CREATED_AT = datetime(2025, 5, 30, 9, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def clock() -> Clock:
    return FixedClock(_NOW)


def _active_view(
    *,
    short_code: str = "active12",
    long_url: str = "https://example.com/active",
) -> LinkView:
    return LinkView(
        short_code=short_code,
        long_url=long_url,
        status=LinkStatus.ACTIVE,
        created_at=_CREATED_AT,
    )


def _inactive_view(
    *,
    short_code: str = "gone1234",
    long_url: str = "https://example.com/gone",
) -> LinkView:
    return LinkView(
        short_code=short_code,
        long_url=long_url,
        status=LinkStatus.INACTIVE,
        created_at=_CREATED_AT,
    )


# ---------------------------------------------------------------------------
# Format validation (Req 3.7)
# ---------------------------------------------------------------------------


class TestResolveValidation:
    """Bad short_code format short-circuits before any Read_DB call."""

    @pytest.mark.parametrize(
        "bad_code",
        [
            "",
            "abc",
            "abcdefghijk",  # 11 chars
            "abc-def",
            "abc def",
        ],
    )
    async def test_invalid_format_raises_without_read_db_call(
        self, clock: Clock, bad_code: str
    ) -> None:
        repo = TripwireReadRepo()
        bus = RecordingEventBus()
        handler = ResolveShortCodeHandler(read_repo=repo, event_bus=bus, clock=clock)

        with pytest.raises(InvalidShortCodeError):
            await handler.handle(bad_code)

        # No publish either: the click can't happen if the redirect didn't.
        assert bus.published == []


# ---------------------------------------------------------------------------
# Not found (Req 3.4)
# ---------------------------------------------------------------------------


class TestResolveNotFound:
    async def test_missing_link_view_raises_link_not_found_error(
        self, clock: Clock
    ) -> None:
        repo = StaticReadRepo(view=None)
        bus = RecordingEventBus()
        handler = ResolveShortCodeHandler(read_repo=repo, event_bus=bus, clock=clock)

        with pytest.raises(LinkNotFoundError) as exc_info:
            await handler.handle("missing1")

        assert exc_info.value.short_code == "missing1"
        # The handler does query the Read_DB; it just doesn't publish.
        assert repo.calls == ["missing1"]
        assert bus.published == []


# ---------------------------------------------------------------------------
# Inactive (Req 3.5)
# ---------------------------------------------------------------------------


class TestResolveInactive:
    async def test_inactive_link_raises_link_inactive_error(
        self, clock: Clock
    ) -> None:
        repo = StaticReadRepo(view=_inactive_view(short_code="gone1234"))
        bus = RecordingEventBus()
        handler = ResolveShortCodeHandler(read_repo=repo, event_bus=bus, clock=clock)

        with pytest.raises(LinkInactiveError) as exc_info:
            await handler.handle("gone1234")

        assert exc_info.value.short_code == "gone1234"
        # Still no click is published when the link is inactive.
        assert bus.published == []


# ---------------------------------------------------------------------------
# Successful redirect + LinkClicked publish (Req 3.1, 3.2)
# ---------------------------------------------------------------------------


class TestResolveSuccess:
    async def test_success_returns_long_url_and_published_flag(
        self, clock: Clock
    ) -> None:
        repo = StaticReadRepo(view=_active_view())
        bus = RecordingEventBus(return_value=True)
        handler = ResolveShortCodeHandler(read_repo=repo, event_bus=bus, clock=clock)

        long_url, published_flag = await handler.handle("active12")

        assert long_url == "https://example.com/active"
        assert published_flag is True

    async def test_success_publishes_link_clicked_with_event_metadata(
        self, clock: Clock
    ) -> None:
        repo = StaticReadRepo(view=_active_view(short_code="metric1"))
        bus = RecordingEventBus(return_value=True)
        handler = ResolveShortCodeHandler(read_repo=repo, event_bus=bus, clock=clock)

        metadata: dict[str, Any] = {"user_agent": "pytest", "ip": "127.0.0.1"}
        await handler.handle("metric1", request_metadata=metadata)

        assert len(bus.published) == 1
        event = bus.published[0]
        assert isinstance(event, LinkClicked)
        assert event.short_code == "metric1"
        assert event.occurred_at == _NOW
        assert event.request_metadata == metadata
        # The handler defensively copies metadata so that mutations to the
        # caller's dict do not leak into the event payload.
        metadata["mutated"] = "after-publish"
        assert "mutated" not in event.request_metadata

    async def test_success_emits_event_with_default_empty_metadata(
        self, clock: Clock
    ) -> None:
        # When no request_metadata is supplied, the published event still
        # has a well-formed (empty) dict so projector code can index into
        # it without ``None`` checks.
        repo = StaticReadRepo(view=_active_view(short_code="nometaX"))
        bus = RecordingEventBus(return_value=True)
        handler = ResolveShortCodeHandler(read_repo=repo, event_bus=bus, clock=clock)

        await handler.handle("nometaX")

        assert len(bus.published) == 1
        event = bus.published[0]
        assert isinstance(event, LinkClicked)
        assert event.request_metadata == {}


# ---------------------------------------------------------------------------
# Publish failure still returns redirect (Req 3.3)
# ---------------------------------------------------------------------------


class TestResolvePublishFailure:
    """Publish failure (timeout *or* exception) MUST NOT block the redirect."""

    async def test_publish_timeout_returns_false_but_still_yields_long_url(
        self, clock: Clock
    ) -> None:
        repo = StaticReadRepo(view=_active_view(short_code="slowbus"))
        bus = TimeoutEventBus()
        handler = ResolveShortCodeHandler(read_repo=repo, event_bus=bus, clock=clock)

        long_url, published_flag = await handler.handle("slowbus")

        # The redirect target is still returned to the caller; the boolean
        # carries the "publish dropped" signal up so the access log can note
        # it. Req 3.3 is explicit that the 302 must still be served.
        assert long_url == "https://example.com/active"
        assert published_flag is False
        # The handler did attempt to publish, so the bus saw the event
        # before deciding to time out.
        assert len(bus.published) == 1

    async def test_publish_exception_does_not_propagate(
        self, clock: Clock
    ) -> None:
        # A real EventBus subclass could explode (closed queue during
        # shutdown, broken serializer, etc.). The handler must swallow any
        # such error and still return the redirect.
        repo = StaticReadRepo(view=_active_view(short_code="boomBus"))
        bus = ExceptionEventBus(RuntimeError("bus is busted"))
        handler = ResolveShortCodeHandler(read_repo=repo, event_bus=bus, clock=clock)

        long_url, published_flag = await handler.handle("boomBus")

        assert long_url == "https://example.com/active"
        assert published_flag is False
