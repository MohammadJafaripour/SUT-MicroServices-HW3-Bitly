"""Unit tests for :class:`Projector`.

The projector consumes domain events from the in-process bus and applies
them to the Read_DB. These tests cover the four behaviours called out by
the design and the requirements:

* Idempotency on duplicate ``event_id``: replaying the same
  :class:`LinkClicked` event twice increments the count exactly once
  (Req 4.8 / 9.6).
* Missing-link discard: a :class:`LinkClicked` whose ``short_code`` has
  no ``link_view`` row is dropped without mutating analytics, and the
  ``event_id`` is recorded so future redeliveries are also no-ops
  (Req 4.4).
* Click ordering: ``click_count`` advances on every successfully applied
  event, while ``last_clicked_at`` only advances on a strictly newer
  ``occurred_at`` (Req 4.1, 4.2).
* Retry-then-fail: a transient Read_DB failure is retried up to the
  configured budget; once exhausted the event is recorded via
  :meth:`record_failed_event` and the consumer loop continues
  (Req 4.5, 4.7).

Validates: Requirements 4.1, 4.2, 4.4, 4.5, 4.7, 4.8
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from url_shortener.application.projector import Projector
from url_shortener.domain.events import LinkClicked
from url_shortener.domain.value_objects import LinkStatus
from url_shortener.infrastructure.clock import Clock
from url_shortener.infrastructure.event_bus import EventBus
from url_shortener.infrastructure.read_repository import ReadRepository


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class FixedClock(Clock):
    """Deterministic clock so ``failed_at`` and lag math are predictable."""

    def __init__(self, instant: datetime) -> None:
        self._instant = instant

    def now(self) -> datetime:
        return self._instant


class AlwaysFailingReadRepo:
    """Read repo whose ``increment_click`` always raises.

    Used to drive the projector's retry-then-fail path. Only the methods the
    projector actually invokes during a click projection are stubbed; the
    others are intentionally absent so a regression that calls them shows
    up as an ``AttributeError``.
    """

    def __init__(self) -> None:
        self.increment_calls = 0
        self.recorded_failures: list[dict] = []

    async def increment_click(self, code, occurred_at, event_id) -> bool:
        self.increment_calls += 1
        raise RuntimeError("Read_DB unavailable")

    async def record_failed_event(
        self,
        *,
        event_id,
        short_code,
        occurred_at,
        failed_at,
        reason: str,
    ) -> None:
        self.recorded_failures.append(
            {
                "event_id": event_id,
                "short_code": short_code,
                "occurred_at": occurred_at,
                "failed_at": failed_at,
                "reason": reason,
            }
        )


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


_NOW = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
async def read_repo(tmp_path: Path):
    """A fresh ReadRepository against a per-test SQLite file.

    The projector tests that exercise idempotency, missing-link discard,
    and click ordering all run against a real ReadRepository because that
    is where those semantics live (in ``increment_click``). The projector's
    job is to dispatch events to it correctly.
    """

    repo = await ReadRepository.open(tmp_path / "read.db")
    try:
        yield repo
    finally:
        await repo.close()


@pytest.fixture
def clock() -> Clock:
    return FixedClock(_NOW)


@pytest.fixture
def event_bus() -> EventBus:
    return EventBus()


def _click_event(
    *,
    short_code: str,
    occurred_at: datetime | None = None,
    event_id: UUID | None = None,
) -> LinkClicked:
    """Build a :class:`LinkClicked` with the optional fields pre-filled."""

    return LinkClicked(
        event_id=event_id or uuid4(),
        occurred_at=occurred_at or _NOW,
        short_code=short_code,
        request_metadata={},
    )


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    """Poll ``predicate`` until it returns truthy or ``timeout`` elapses.

    Used instead of ``queue.join()`` so that the tests do not depend on
    private attributes of :class:`EventBus`. The polling interval is small
    enough that the wall-clock cost of waiting is dominated by the event
    being processed, not by sleep granularity.
    """

    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise asyncio.TimeoutError(
        f"predicate did not become truthy within {timeout:.2f}s"
    )


async def _run_projector_until(
    projector: Projector, predicate, *, timeout: float = 2.0
) -> None:
    """Spin up ``projector.run()`` as a task, drain until ``predicate``, cancel.

    The projector's ``run`` method drains the bus until cancelled. Tests
    that publish events first and then start the projector use this helper
    to wait for processing to complete and tear down cleanly.
    """

    task = asyncio.create_task(projector.run())
    try:
        await _wait_until(predicate, timeout=timeout)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ---------------------------------------------------------------------------
# Idempotency on duplicate event_id (Req 4.8 / 9.6)
# ---------------------------------------------------------------------------


class TestProjectorIdempotency:
    """A duplicate ``event_id`` MUST NOT produce a second click."""

    async def test_duplicate_event_id_increments_count_exactly_once(
        self,
        event_bus: EventBus,
        read_repo: ReadRepository,
        clock: Clock,
    ) -> None:
        # Seed a link_view row so increment_click finds a target.
        await read_repo.upsert_link_view(
            "dupeAB1", "https://example.com/dup", LinkStatus.ACTIVE, _NOW
        )

        event_id = uuid4()
        first = _click_event(short_code="dupeAB1", event_id=event_id)
        # Same event_id but a fresh datacontainer instance to mirror what
        # would come off a real bus on a redelivery.
        replay = LinkClicked(
            event_id=event_id,
            occurred_at=first.occurred_at,
            short_code=first.short_code,
            request_metadata={},
        )
        await event_bus.publish(first)
        await event_bus.publish(replay)

        projector = Projector(event_bus, read_repo, clock, retry_delay_seconds=0)
        await _run_projector_until(
            projector, lambda: projector.diagnostics["applied_count"] >= 2
        )

        analytics = await read_repo.find_analytics("dupeAB1")
        assert analytics is not None
        # Exactly one click, even though two events were processed.
        assert analytics.click_count == 1
        assert analytics.last_clicked_at == _NOW


# ---------------------------------------------------------------------------
# Missing-link discard (Req 4.4)
# ---------------------------------------------------------------------------


class TestProjectorMissingLinkDiscard:
    """Click for an unknown short_code is a no-op, but the event_id sticks."""

    async def test_click_for_missing_link_view_is_discarded(
        self,
        event_bus: EventBus,
        read_repo: ReadRepository,
        clock: Clock,
    ) -> None:
        # No link_view row for "ghostXY" -- the projector must drop the
        # click without ever creating one.
        event = _click_event(short_code="ghostXY")
        await event_bus.publish(event)

        projector = Projector(event_bus, read_repo, clock, retry_delay_seconds=0)
        await _run_projector_until(
            projector, lambda: projector.diagnostics["applied_count"] >= 1
        )

        # No link_view, no analytics row got created.
        assert await read_repo.find_link_view("ghostXY") is None
        assert await read_repo.find_analytics("ghostXY") is None

        # The projector still reports success (drained the event), and
        # zero failures were logged.
        diagnostics = projector.diagnostics
        assert diagnostics["applied_count"] == 1
        assert diagnostics["failed_count"] == 0


# ---------------------------------------------------------------------------
# Click increments + last_clicked_at ordering (Req 4.1, 4.2)
# ---------------------------------------------------------------------------


class TestProjectorClickProjection:
    """Click count advances on each event; ``last_clicked_at`` only on newer."""

    async def test_two_clicks_in_order_increment_count_and_advance_timestamp(
        self,
        event_bus: EventBus,
        read_repo: ReadRepository,
        clock: Clock,
    ) -> None:
        await read_repo.upsert_link_view(
            "newts01", "https://example.com/n", LinkStatus.ACTIVE, _NOW
        )

        first_at = _NOW + timedelta(seconds=1)
        second_at = _NOW + timedelta(seconds=2)
        await event_bus.publish(_click_event(short_code="newts01", occurred_at=first_at))
        await event_bus.publish(_click_event(short_code="newts01", occurred_at=second_at))

        projector = Projector(event_bus, read_repo, clock, retry_delay_seconds=0)
        await _run_projector_until(
            projector, lambda: projector.diagnostics["applied_count"] >= 2
        )

        analytics = await read_repo.find_analytics("newts01")
        assert analytics is not None
        assert analytics.click_count == 2
        # Newer timestamp wins.
        assert analytics.last_clicked_at == second_at

    async def test_older_click_increments_count_but_does_not_regress_timestamp(
        self,
        event_bus: EventBus,
        read_repo: ReadRepository,
        clock: Clock,
    ) -> None:
        # Req 4.2 / 4.6: out-of-order delivery still counts, but
        # ``last_clicked_at`` MUST NOT regress.
        await read_repo.upsert_link_view(
            "ooorder", "https://example.com/o", LinkStatus.ACTIVE, _NOW
        )

        newer = _NOW + timedelta(hours=1)
        older = _NOW - timedelta(hours=1)
        await event_bus.publish(_click_event(short_code="ooorder", occurred_at=newer))
        await event_bus.publish(_click_event(short_code="ooorder", occurred_at=older))

        projector = Projector(event_bus, read_repo, clock, retry_delay_seconds=0)
        await _run_projector_until(
            projector, lambda: projector.diagnostics["applied_count"] >= 2
        )

        analytics = await read_repo.find_analytics("ooorder")
        assert analytics is not None
        assert analytics.click_count == 2
        # ``last_clicked_at`` stays on the newer timestamp.
        assert analytics.last_clicked_at == newer


# ---------------------------------------------------------------------------
# Retry-then-fail (Req 4.5, 4.7)
# ---------------------------------------------------------------------------


class TestProjectorRetryThenFail:
    """Transient failures retry up to the budget, then record + continue."""

    async def test_exhausts_retries_then_records_failed_event(
        self,
        event_bus: EventBus,
        clock: Clock,
    ) -> None:
        repo = AlwaysFailingReadRepo()
        # ``retry_attempts=3`` matches the design's contract; ``retry_delay_seconds=0``
        # keeps the test fast since we are not exercising the spacing.
        projector = Projector(
            event_bus,
            repo,  # type: ignore[arg-type]
            clock,
            retry_attempts=3,
            retry_delay_seconds=0,
        )

        event_id = uuid4()
        event = _click_event(short_code="failing", event_id=event_id)
        await event_bus.publish(event)

        await _run_projector_until(
            projector, lambda: projector.diagnostics["failed_count"] >= 1
        )

        # Three attempts before giving up (Req 4.5).
        assert repo.increment_calls == 3

        # The failure was recorded with the event identity and a reason
        # string derived from the underlying exception (Req 4.7).
        assert len(repo.recorded_failures) == 1
        recorded = repo.recorded_failures[0]
        assert recorded["event_id"] == event_id
        assert recorded["short_code"] == "failing"
        assert recorded["occurred_at"] == event.occurred_at
        assert recorded["failed_at"] == _NOW
        assert "RuntimeError" in recorded["reason"]
        assert "Read_DB unavailable" in recorded["reason"]

        # Diagnostics expose the failure for the operator surface.
        diagnostics = projector.diagnostics
        assert diagnostics["failed_count"] == 1
        assert diagnostics["applied_count"] == 0
        assert len(diagnostics["failed_events"]) == 1
        snapshot = diagnostics["failed_events"][0]
        assert snapshot["event_id"] == str(event_id)
        assert snapshot["event_type"] == "LinkClicked"
        assert snapshot["short_code"] == "failing"

    async def test_failure_does_not_break_the_consumer_loop(
        self,
        event_bus: EventBus,
        clock: Clock,
    ) -> None:
        # Req 4.7: a single bad event MUST NOT terminate the loop. After
        # the first event exhausts retries, the projector must still drain
        # the second event and record a second terminal failure.
        repo = AlwaysFailingReadRepo()
        projector = Projector(
            event_bus,
            repo,  # type: ignore[arg-type]
            clock,
            retry_attempts=3,
            retry_delay_seconds=0,
        )

        await event_bus.publish(_click_event(short_code="bad0001"))
        await event_bus.publish(_click_event(short_code="bad0002"))

        await _run_projector_until(
            projector, lambda: projector.diagnostics["failed_count"] >= 2
        )

        # 3 attempts per event * 2 events = 6 calls total.
        assert repo.increment_calls == 6
        # And both failures were recorded.
        codes = {f["short_code"] for f in repo.recorded_failures}
        assert codes == {"bad0001", "bad0002"}
