"""Unit tests for :class:`CreateLinkHandler`.

The handler is the use-case behind ``POST /links``. These tests verify the
five behaviours called out in the design and the requirements:

* Invalid ``long_url`` short-circuits with :class:`InvalidLongURLError`
  before any short-code generation or Write_DB I/O happens (Req 1.5).
* The success path persists the link, builds the correct ``full_url`` from
  the configured base URL, and publishes the matching :class:`LinkCreated`
  event (Req 1.1, 1.2, 1.4).
* The collision-retry loop walks fresh short codes until one commits
  within the 5-attempt budget (Req 1.3).
* Five consecutive collisions exhaust the budget and surface as
  :class:`ShortCodeGenerationError` (Req 1.3).

Validates: Requirements 1.1, 1.2, 1.3, 1.5
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

from url_shortener.application.create_link import (
    CreateLinkHandler,
    ShortCodeGenerationError,
)
from url_shortener.domain.events import LinkCreated
from url_shortener.domain.link import Link
from url_shortener.domain.value_objects import (
    InvalidLongURLError,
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
    """Returns a constant timestamp so created_at / occurred_at are predictable."""

    def __init__(self, instant: datetime) -> None:
        self._instant = instant

    def now(self) -> datetime:
        return self._instant


class FakeShortCodeGenerator:
    """Yields a fixed sequence of short codes.

    Mirrors the duck-type expected by :class:`CreateLinkHandler`
    (a single :meth:`generate` method) so the collision-retry loop can be
    exercised deterministically without leaning on RNG seeding tricks.
    """

    def __init__(self, codes) -> None:
        self._iter = iter(codes)
        self.calls = 0

    def generate(self) -> ShortCode:
        self.calls += 1
        try:
            value = next(self._iter)
        except StopIteration as exc:  # pragma: no cover - defensive
            raise AssertionError(
                "FakeShortCodeGenerator exhausted -- handler asked for "
                f"{self.calls} codes but only {self.calls - 1} were configured"
            ) from exc
        return value if isinstance(value, ShortCode) else ShortCode(value)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


_FIXED_NOW = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
async def write_repo(tmp_path: Path):
    """A fresh :class:`WriteRepository` against a per-test SQLite file."""
    repo = await WriteRepository.open(tmp_path / "write.db")
    try:
        yield repo
    finally:
        await repo.close()


@pytest.fixture
def clock() -> Clock:
    return FixedClock(_FIXED_NOW)


@pytest.fixture
def event_bus() -> EventBus:
    return EventBus()


def _make_handler(
    *,
    write_repo: WriteRepository,
    clock: Clock,
    event_bus: EventBus,
    short_code_generator: FakeShortCodeGenerator,
    base_url: str = "https://short.example",
) -> CreateLinkHandler:
    return CreateLinkHandler(
        clock=clock,
        short_code_generator=short_code_generator,
        write_repository=write_repo,
        event_bus=event_bus,
        base_url=base_url,
    )


async def _seed_link(
    repo: WriteRepository, short_code: str, *, long_url: str | None = None
) -> None:
    """Pre-insert a link so that future inserts of the same code collide."""

    link = Link(
        short_code=ShortCode(short_code),
        long_url=LongURL(long_url or f"https://example.com/seed/{short_code}"),
        status=LinkStatus.ACTIVE,
        created_at=_FIXED_NOW,
    )
    await repo.insert_link(link)


# ---------------------------------------------------------------------------
# Validation (Req 1.5)
# ---------------------------------------------------------------------------


class TestCreateLinkValidation:
    """Bad ``long_url`` short-circuits before any I/O happens."""

    async def test_invalid_long_url_raises_validation_error(
        self,
        write_repo: WriteRepository,
        clock: Clock,
        event_bus: EventBus,
    ) -> None:
        # The generator is configured with no codes; a single ``generate()``
        # call would raise. The handler must therefore validate the URL
        # before ever asking for a short code.
        gen = FakeShortCodeGenerator([])
        handler = _make_handler(
            write_repo=write_repo,
            clock=clock,
            event_bus=event_bus,
            short_code_generator=gen,
        )

        with pytest.raises(InvalidLongURLError):
            await handler.handle("not-a-url")

        assert gen.calls == 0, "generator must not be touched on invalid URL"

    @pytest.mark.parametrize(
        "bad_url",
        [
            "",  # empty
            "ftp://example.com",  # disallowed scheme
            "https://",  # missing host
        ],
    )
    async def test_other_invalid_urls_also_short_circuit(
        self,
        write_repo: WriteRepository,
        clock: Clock,
        event_bus: EventBus,
        bad_url: str,
    ) -> None:
        gen = FakeShortCodeGenerator([])
        handler = _make_handler(
            write_repo=write_repo,
            clock=clock,
            event_bus=event_bus,
            short_code_generator=gen,
        )

        with pytest.raises(InvalidLongURLError):
            await handler.handle(bad_url)

        assert gen.calls == 0


# ---------------------------------------------------------------------------
# Success path (Req 1.1, 1.2)
# ---------------------------------------------------------------------------


class TestCreateLinkSuccess:
    """Happy path: persists the row, returns the short link, emits the event."""

    async def test_returns_short_code_and_full_url(
        self,
        write_repo: WriteRepository,
        clock: Clock,
        event_bus: EventBus,
    ) -> None:
        gen = FakeShortCodeGenerator(["abcde12"])
        handler = _make_handler(
            write_repo=write_repo,
            clock=clock,
            event_bus=event_bus,
            short_code_generator=gen,
            base_url="https://short.example/",  # trailing slash should be stripped
        )

        short_code, full_url = await handler.handle("https://example.com/foo")

        assert short_code == "abcde12"
        # Trailing slash on base_url is normalized away at construction.
        assert full_url == "https://short.example/abcde12"
        assert gen.calls == 1

    async def test_persists_active_link_in_write_db(
        self,
        write_repo: WriteRepository,
        clock: Clock,
        event_bus: EventBus,
    ) -> None:
        gen = FakeShortCodeGenerator(["persist"])
        handler = _make_handler(
            write_repo=write_repo,
            clock=clock,
            event_bus=event_bus,
            short_code_generator=gen,
        )

        await handler.handle("https://example.com/foo")

        loaded = await write_repo.find_by_code(ShortCode("persist"))
        assert loaded is not None
        assert loaded.status is LinkStatus.ACTIVE
        assert str(loaded.long_url) == "https://example.com/foo"
        assert loaded.created_at == _FIXED_NOW
        assert loaded.deactivated_at is None

    async def test_publishes_link_created_event_after_commit(
        self,
        write_repo: WriteRepository,
        clock: Clock,
        event_bus: EventBus,
    ) -> None:
        gen = FakeShortCodeGenerator(["publish"])
        handler = _make_handler(
            write_repo=write_repo,
            clock=clock,
            event_bus=event_bus,
            short_code_generator=gen,
        )

        await handler.handle("https://example.com/bar")

        # Pull the published event off the bus; it must match what we
        # persisted, both in identity (short_code, long_url) and in time.
        async def _consume() -> object:
            async for event in event_bus.subscribe():
                return event
            raise AssertionError("subscriber exited without yielding")

        published = await asyncio.wait_for(_consume(), timeout=1.0)
        assert isinstance(published, LinkCreated)
        assert published.short_code == "publish"
        assert published.long_url == "https://example.com/bar"
        assert published.occurred_at == _FIXED_NOW


# ---------------------------------------------------------------------------
# Collision retry (Req 1.3)
# ---------------------------------------------------------------------------


class TestCreateLinkCollisionRetry:
    """Bounded 5-attempt retry loop over freshly generated short codes."""

    async def test_retry_succeeds_within_five_attempts(
        self,
        write_repo: WriteRepository,
        clock: Clock,
        event_bus: EventBus,
    ) -> None:
        # Pre-seed four codes so the first four attempts collide; the fifth
        # candidate is fresh and must commit. This is the boundary case that
        # uses the entire attempt budget without exhausting it.
        for code in ("collid1", "collid2", "collid3", "collid4"):
            await _seed_link(write_repo, code)

        gen = FakeShortCodeGenerator(
            ["collid1", "collid2", "collid3", "collid4", "winner1"]
        )
        handler = _make_handler(
            write_repo=write_repo,
            clock=clock,
            event_bus=event_bus,
            short_code_generator=gen,
        )

        short_code, full_url = await handler.handle("https://example.com/foo")

        assert short_code == "winner1"
        assert full_url == "https://short.example/winner1"
        # Exactly 5 attempts: four collisions + one commit.
        assert gen.calls == 5

        loaded = await write_repo.find_by_code(ShortCode("winner1"))
        assert loaded is not None
        assert str(loaded.long_url) == "https://example.com/foo"

    async def test_six_consecutive_collisions_raise_short_code_generation_error(
        self,
        write_repo: WriteRepository,
        clock: Clock,
        event_bus: EventBus,
    ) -> None:
        # Pre-seed all five candidates the generator will yield. The handler
        # exhausts its attempt budget without a commit, which is the
        # ``HTTP 500`` failure path from Req 1.3.
        codes = ["clash01", "clash02", "clash03", "clash04", "clash05"]
        for code in codes:
            await _seed_link(write_repo, code)

        # Include a sixth candidate to demonstrate intent: even if the
        # handler asked for one more, it would also collide. The handler
        # MUST NOT reach for it because the budget is 5.
        gen = FakeShortCodeGenerator(codes + ["clash06"])
        handler = _make_handler(
            write_repo=write_repo,
            clock=clock,
            event_bus=event_bus,
            short_code_generator=gen,
        )

        with pytest.raises(ShortCodeGenerationError) as exc_info:
            await handler.handle("https://example.com/foo")

        assert exc_info.value.attempts == 5
        # The handler stopped after consuming exactly the configured budget;
        # ``clash06`` was never asked for.
        assert gen.calls == 5

    async def test_failed_attempts_publish_no_event(
        self,
        write_repo: WriteRepository,
        clock: Clock,
        event_bus: EventBus,
    ) -> None:
        # Publishing inside the retry loop would surface phantom
        # ``LinkCreated`` events for rows that never committed. The handler
        # must publish only after a successful insert.
        codes = ["e1aaaaa", "e2aaaaa", "e3aaaaa", "e4aaaaa", "e5aaaaa"]
        for code in codes:
            await _seed_link(write_repo, code)

        gen = FakeShortCodeGenerator(codes)
        handler = _make_handler(
            write_repo=write_repo,
            clock=clock,
            event_bus=event_bus,
            short_code_generator=gen,
        )

        with pytest.raises(ShortCodeGenerationError):
            await handler.handle("https://example.com/foo")

        # The bus's queue should be empty: no event was published on the
        # failure path. ``qsize`` is the cheapest non-blocking probe.
        assert event_bus._queue.qsize() == 0
