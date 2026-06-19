"""Unit tests for :class:`DeactivateLinkHandler`.

The handler is the use-case behind ``POST /links/{short_code}/deactivate``.
These tests cover the four behaviours from the design and requirements:

* Format validation short-circuits before any Write_DB I/O (Req 2.6).
* Unknown short_code → :class:`LinkNotFoundError`, with no Write_DB
  mutation (Req 2.4).
* Already-inactive link → :class:`LinkAlreadyInactiveError`, with no
  Write_DB mutation (Req 2.5).
* Success path returns the deactivation tuple, persists the new lifecycle
  fields, and preserves ``short_code``, ``long_url``, and ``created_at``
  (Req 2.7).

Validates: Requirements 2.4, 2.5, 2.6, 2.7
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from url_shortener.application.deactivate_link import (
    DeactivateLinkHandler,
    LinkAlreadyInactiveError,
    LinkNotFoundError,
)
from url_shortener.domain.events import LinkDeactivated
from url_shortener.domain.link import Link
from url_shortener.domain.value_objects import (
    InvalidShortCodeError,
    LinkStatus,
    LongURL,
    ShortCode,
)
from url_shortener.infrastructure.clock import Clock
from url_shortener.infrastructure.event_bus import EventBus
from url_shortener.infrastructure.write_repository import WriteRepository


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class FixedClock(Clock):
    """Returns a constant timestamp so deactivated_at is predictable."""

    def __init__(self, instant: datetime) -> None:
        self._instant = instant

    def now(self) -> datetime:
        return self._instant


class TripwireRepo:
    """Read/write helper that fails the test if any method is invoked.

    Used on the format-validation path to assert that an invalid short code
    short-circuits before any Write_DB call (Req 2.6).
    """

    async def find_by_code(self, code):  # pragma: no cover - asserted not called
        raise AssertionError("find_by_code must not be called for invalid format")

    async def update_status(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("update_status must not be called for invalid format")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


_CREATED_AT = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
_DEACTIVATED_AT = _CREATED_AT + timedelta(hours=2)


@pytest.fixture
async def write_repo(tmp_path: Path):
    repo = await WriteRepository.open(tmp_path / "write.db")
    try:
        yield repo
    finally:
        await repo.close()


@pytest.fixture
def event_bus() -> EventBus:
    return EventBus()


def _make_handler(
    *,
    write_repo,
    event_bus: EventBus,
    clock: Clock | None = None,
) -> DeactivateLinkHandler:
    return DeactivateLinkHandler(
        clock=clock or FixedClock(_DEACTIVATED_AT),
        write_repo=write_repo,
        event_bus=event_bus,
    )


async def _seed_active_link(
    repo: WriteRepository,
    *,
    short_code: str,
    long_url: str,
    created_at: datetime = _CREATED_AT,
) -> None:
    link = Link(
        short_code=ShortCode(short_code),
        long_url=LongURL(long_url),
        status=LinkStatus.ACTIVE,
        created_at=created_at,
    )
    await repo.insert_link(link)


async def _seed_inactive_link(
    repo: WriteRepository,
    *,
    short_code: str,
    long_url: str,
    created_at: datetime = _CREATED_AT,
    deactivated_at: datetime = _DEACTIVATED_AT,
) -> None:
    link = Link(
        short_code=ShortCode(short_code),
        long_url=LongURL(long_url),
        status=LinkStatus.INACTIVE,
        created_at=created_at,
        deactivated_at=deactivated_at,
    )
    await repo.insert_link(link)


# ---------------------------------------------------------------------------
# Format validation (Req 2.6)
# ---------------------------------------------------------------------------


class TestDeactivateValidation:
    """Bad short_code format short-circuits before any Write_DB lookup."""

    @pytest.mark.parametrize(
        "bad_code",
        [
            "",  # empty
            "abc",  # too short
            "abcdefghijk",  # too long (11 chars)
            "abc-def",  # disallowed character
            "abc def",  # space
        ],
    )
    async def test_invalid_format_raises_without_repo_call(
        self, event_bus: EventBus, bad_code: str
    ) -> None:
        # The Tripwire repo asserts the handler never touches the DB.
        handler = _make_handler(write_repo=TripwireRepo(), event_bus=event_bus)

        with pytest.raises(InvalidShortCodeError):
            await handler.handle(bad_code)

        # No event was emitted either.
        assert event_bus._queue.qsize() == 0


# ---------------------------------------------------------------------------
# Not found (Req 2.4)
# ---------------------------------------------------------------------------


class TestDeactivateNotFound:
    """Unknown short_code raises and leaves the Write_DB untouched."""

    async def test_unknown_code_raises_link_not_found_error(
        self, write_repo: WriteRepository, event_bus: EventBus
    ) -> None:
        handler = _make_handler(write_repo=write_repo, event_bus=event_bus)

        with pytest.raises(LinkNotFoundError) as exc_info:
            await handler.handle("missing1")

        assert exc_info.value.short_code == "missing1"
        # No event was emitted on the failure path.
        assert event_bus._queue.qsize() == 0


# ---------------------------------------------------------------------------
# Already inactive (Req 2.5)
# ---------------------------------------------------------------------------


class TestDeactivateAlreadyInactive:
    """Re-deactivation surfaces ``LinkAlreadyInactiveError`` and is a no-op."""

    async def test_already_inactive_link_raises(
        self, write_repo: WriteRepository, event_bus: EventBus
    ) -> None:
        await _seed_inactive_link(
            write_repo,
            short_code="alreadyX",
            long_url="https://example.com/already",
        )
        handler = _make_handler(write_repo=write_repo, event_bus=event_bus)

        with pytest.raises(LinkAlreadyInactiveError):
            await handler.handle("alreadyX")

    async def test_already_inactive_path_does_not_modify_write_db(
        self, write_repo: WriteRepository, event_bus: EventBus
    ) -> None:
        # Req 2.5 guarantees the 409 path performs no mutation. Verify the
        # row's columns are byte-for-byte identical before and after.
        await _seed_inactive_link(
            write_repo,
            short_code="noTouch",
            long_url="https://example.com/no-touch",
        )
        before = await write_repo.find_by_code(ShortCode("noTouch"))
        assert before is not None  # sanity

        handler = _make_handler(write_repo=write_repo, event_bus=event_bus)
        with pytest.raises(LinkAlreadyInactiveError):
            await handler.handle("noTouch")

        after = await write_repo.find_by_code(ShortCode("noTouch"))
        assert after == before
        # And no event was published on the failure path.
        assert event_bus._queue.qsize() == 0


# ---------------------------------------------------------------------------
# Success path (Req 2.7)
# ---------------------------------------------------------------------------


class TestDeactivateSuccess:
    """Successful deactivation persists, publishes, and preserves identity."""

    async def test_returns_short_code_status_and_timestamp(
        self, write_repo: WriteRepository, event_bus: EventBus
    ) -> None:
        await _seed_active_link(
            write_repo, short_code="successZ", long_url="https://example.com/z"
        )
        handler = _make_handler(write_repo=write_repo, event_bus=event_bus)

        result = await handler.handle("successZ")

        assert result == ("successZ", "inactive", _DEACTIVATED_AT)

    async def test_preserves_created_at_and_long_url(
        self, write_repo: WriteRepository, event_bus: EventBus
    ) -> None:
        # Req 2.7: deactivation must leave short_code, long_url, and
        # created_at intact in the Write_DB.
        await _seed_active_link(
            write_repo,
            short_code="keepid7",
            long_url="https://example.com/keep",
            created_at=_CREATED_AT,
        )
        handler = _make_handler(write_repo=write_repo, event_bus=event_bus)

        await handler.handle("keepid7")

        loaded = await write_repo.find_by_code(ShortCode("keepid7"))
        assert loaded is not None
        assert loaded.short_code == ShortCode("keepid7")
        assert loaded.long_url == LongURL("https://example.com/keep")
        assert loaded.created_at == _CREATED_AT
        # Lifecycle fields advanced as expected.
        assert loaded.status is LinkStatus.INACTIVE
        assert loaded.deactivated_at == _DEACTIVATED_AT

    async def test_publishes_link_deactivated_event(
        self, write_repo: WriteRepository, event_bus: EventBus
    ) -> None:
        await _seed_active_link(
            write_repo, short_code="pubevt7", long_url="https://example.com/p"
        )
        handler = _make_handler(write_repo=write_repo, event_bus=event_bus)

        await handler.handle("pubevt7")

        async def _consume() -> object:
            async for event in event_bus.subscribe():
                return event
            raise AssertionError("subscriber exited without yielding")

        published = await asyncio.wait_for(_consume(), timeout=1.0)
        assert isinstance(published, LinkDeactivated)
        assert published.short_code == "pubevt7"
        assert published.occurred_at == _DEACTIVATED_AT
