"""Unit tests for :class:`EventBus`.

The event bus is a single-process, single-consumer FIFO between command
handlers and the projector. These tests cover:

* Round-trip publish/subscribe delivers each event exactly once.
* FIFO ordering is preserved across heterogeneous event types.
* :meth:`await_publish` returns ``True`` for normal publishes (no timeout).
* The bus is initially empty so a fresh subscriber blocks until something
  is published.

Validates: Requirements 3.2, 3.3, 4.1, 9.3
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from url_shortener.domain.events import LinkClicked, LinkCreated, LinkDeactivated
from url_shortener.infrastructure.event_bus import EventBus


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)


def _make_created(short_code: str) -> LinkCreated:
    return LinkCreated(
        event_id=uuid4(),
        occurred_at=_now(),
        short_code=short_code,
        long_url="https://example.com/" + short_code,
    )


def _make_clicked(short_code: str) -> LinkClicked:
    return LinkClicked(
        event_id=uuid4(),
        occurred_at=_now(),
        short_code=short_code,
        request_metadata={},
    )


def _make_deactivated(short_code: str) -> LinkDeactivated:
    return LinkDeactivated(
        event_id=uuid4(),
        occurred_at=_now(),
        short_code=short_code,
    )


# ---------------------------------------------------------------------------
# Round-trip + ordering (Req 3.2, 4.1)
# ---------------------------------------------------------------------------


class TestPublishSubscribe:
    async def test_publish_subscribe_round_trip_yields_published_event(self) -> None:
        bus = EventBus()
        event = _make_created("rt123abc")

        await bus.publish(event)

        async def _consume_one() -> object:
            async for received in bus.subscribe():
                return received
            raise AssertionError("subscriber exited without yielding")

        received = await asyncio.wait_for(_consume_one(), timeout=1.0)
        assert received is event

    async def test_subscribe_yields_events_in_publish_order(self) -> None:
        # FIFO ordering is what the projector relies on so that
        # ``LinkCreated`` is processed before any ``LinkClicked`` for the
        # same short_code (Req 4.1).
        bus = EventBus()
        events = [
            _make_created("ord1abcd"),
            _make_clicked("ord1abcd"),
            _make_clicked("ord1abcd"),
            _make_deactivated("ord1abcd"),
        ]
        for event in events:
            await bus.publish(event)

        async def _drain(n: int) -> list[object]:
            seen: list[object] = []
            async for event in bus.subscribe():
                seen.append(event)
                if len(seen) == n:
                    return seen
            return seen

        received = await asyncio.wait_for(_drain(len(events)), timeout=1.0)
        assert received == events

    async def test_subscribe_blocks_until_event_is_published(self) -> None:
        # An idle bus must not yield phantom events; the consumer should
        # remain suspended until the producer publishes.
        bus = EventBus()

        async def _consume_one() -> object:
            async for event in bus.subscribe():
                return event
            raise AssertionError("subscriber exited without yielding")

        consumer = asyncio.create_task(_consume_one())
        # Give the event loop a chance to schedule the subscriber. If the
        # subscribe() iterator returned eagerly the task would be done.
        await asyncio.sleep(0)
        assert not consumer.done()

        event = _make_created("idle1234")
        await bus.publish(event)

        received = await asyncio.wait_for(consumer, timeout=1.0)
        assert received is event


# ---------------------------------------------------------------------------
# await_publish (Req 3.3)
# ---------------------------------------------------------------------------


class TestAwaitPublish:
    async def test_await_publish_returns_true_on_success(self) -> None:
        # Unbounded queue + generous timeout: enqueue must succeed and the
        # helper must report success.
        bus = EventBus()
        event = _make_clicked("await123")

        ok = await bus.await_publish(event, timeout=1.0)

        assert ok is True

        async def _consume_one() -> object:
            async for received in bus.subscribe():
                return received
            raise AssertionError("subscriber exited without yielding")

        received = await asyncio.wait_for(_consume_one(), timeout=1.0)
        assert received is event

    async def test_await_publish_preserves_fifo_ordering(self) -> None:
        # Mixing publish() and await_publish() must not reorder events;
        # both helpers ultimately call into the same queue.
        bus = EventBus()
        first = _make_created("mix1abcd")
        second = _make_clicked("mix1abcd")

        await bus.publish(first)
        ok = await bus.await_publish(second, timeout=1.0)
        assert ok is True

        async def _drain(n: int) -> list[object]:
            seen: list[object] = []
            async for event in bus.subscribe():
                seen.append(event)
                if len(seen) == n:
                    return seen
            return seen

        received = await asyncio.wait_for(_drain(2), timeout=1.0)
        assert received == [first, second]
