"""In-process event bus built on :class:`asyncio.Queue`.

The :class:`EventBus` connects command handlers to the read-side
:class:`Projector`. Per the design ("Process topology") a single FastAPI
process hosts both producers and one always-on projector consumer, so an
unbounded :class:`asyncio.Queue` is the simplest correct primitive: writers
never block on backpressure and the single consumer drains FIFO.

The module deliberately exposes two publish entry points:

* :meth:`EventBus.publish` -- the plain async enqueue used by command
  handlers that have already committed to the Write_DB and have no other
  fallback (e.g. ``CreateLinkHandler``, ``DeactivateLinkHandler``).
* :meth:`EventBus.await_publish` -- a bounded variant used by the redirect
  handler, where Requirement 3.3 mandates that a publish stall MUST NOT
  prevent the HTTP 302 from being returned. The helper reports failure as a
  ``bool`` (``True`` = enqueued in time, ``False`` = timed out) so callers
  can log and continue, rather than raising and unwinding the redirect path.

References:
    Requirements: 3.2, 3.3, 4.1, 9.3
    Design: "Components and Interfaces -> Infrastructure Layer -> EventBus"
"""

from __future__ import annotations

import asyncio
import logging
from typing import AsyncIterator

from url_shortener.domain.events import DomainEvent

__all__ = ["EventBus"]

logger = logging.getLogger(__name__)


class EventBus:
    """In-process publish/subscribe queue for :class:`DomainEvent` instances.

    The bus is single-process and intended for a single long-lived consumer
    (the projector). Multiple consumers would each see a disjoint subset of
    events because :class:`asyncio.Queue` delivers each item exactly once;
    the design only requires the projector to be the consumer (see
    Requirement 4.1), so this is fine.
    """

    def __init__(self) -> None:
        # Unbounded by design: the projector is sized for the 100 req/s
        # ceiling in Requirement 4.3 / 9.1, and we never want backpressure
        # on the bus to surface as a redirect failure (Requirement 3.3).
        self._queue: asyncio.Queue[DomainEvent] = asyncio.Queue()

    async def publish(self, event: DomainEvent) -> None:
        """Enqueue ``event`` for asynchronous delivery to the subscriber.

        ``put`` on an unbounded queue completes essentially immediately; the
        coroutine signature is preserved so callers needing a hard time
        bound can layer :func:`asyncio.wait_for` on top via
        :meth:`await_publish`.
        """
        await self._queue.put(event)

    async def subscribe(self) -> AsyncIterator[DomainEvent]:
        """Yield events as they arrive, in FIFO order.

        Designed for a single, long-lived consumer (the projector loop).
        Each yielded event is followed by :meth:`asyncio.Queue.task_done`
        so tests and shutdown helpers can use :meth:`asyncio.Queue.join`
        to wait for the queue to drain before stopping the projector.
        """
        while True:
            event = await self._queue.get()
            try:
                yield event
            finally:
                self._queue.task_done()

    async def await_publish(self, event: DomainEvent, timeout: float) -> bool:
        """Publish ``event`` with a hard timeout, reporting success as a bool.

        Returns ``True`` when the event was enqueued before ``timeout``
        elapsed and ``False`` on timeout. Per Requirement 3.3 the redirect
        handler MUST still return its HTTP 302 even when the publish stalls,
        so this helper deliberately translates an :class:`asyncio.TimeoutError`
        into a ``False`` return value rather than propagating it. A warning
        is logged with the event identity so an operator can correlate the
        drop with the redirect access log.
        """
        try:
            await asyncio.wait_for(self.publish(event), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            logger.warning(
                "event_bus.publish_timeout event_type=%s event_id=%s timeout_seconds=%s",
                type(event).__name__,
                event.event_id,
                timeout,
            )
            return False
