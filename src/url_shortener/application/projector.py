"""Projector: long-running consumer that maintains the Read_DB.

The :class:`Projector` is the read-side of the CQRS divide. It subscribes to
:class:`EventBus` and applies each :class:`DomainEvent` to the
:class:`ReadRepository`:

* :class:`LinkCreated` -> ``upsert_link_view`` (the repository also seeds the
  analytics row via ``INSERT OR IGNORE`` so the click projection's foreign-key
  invariant holds).
* :class:`LinkDeactivated` -> ``set_link_view_status`` to ``inactive`` (the
  historical analytics row is preserved per Requirement 2.7).
* :class:`LinkClicked` -> ``increment_click``, which is idempotent on
  ``event_id`` and treats a missing ``link_view`` as a discard while still
  recording the ``event_id`` so future redeliveries are also no-ops.

A per-event retry policy (3 attempts, >=1 second spacing by default) protects
against transient Read_DB failures (Requirements 4.5, 9.4). When retries are
exhausted, the event is persisted to ``failed_events`` via
:meth:`ReadRepository.record_failed_event` and the consumer loop continues
with the next event (Requirements 4.7, 9.4, 9.5). A single bad event never
breaks the loop.

Per-event publish-to-apply latency is tracked in an in-memory diagnostic that
the interface layer can poll via :attr:`diagnostics` (Requirements 9.1, 9.2,
9.5).

References:
    Requirements: 1.4, 2.2, 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 7.2,
                  7.6, 9.1, 9.2, 9.3, 9.4, 9.5, 9.6
    Design: "Components and Interfaces -> Application Layer -> Projector"
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import datetime
from typing import Any, Deque

from url_shortener.domain.events import (
    DomainEvent,
    LinkClicked,
    LinkCreated,
    LinkDeactivated,
)
from url_shortener.domain.value_objects import LinkStatus
from url_shortener.infrastructure.clock import Clock
from url_shortener.infrastructure.event_bus import EventBus
from url_shortener.infrastructure.read_repository import ReadRepository

__all__ = ["Projector"]

logger = logging.getLogger(__name__)

# Cap on the number of terminally failed events retained in the in-memory
# diagnostic. Sized so an operator can inspect recent incidents without the
# projector growing unboundedly under sustained failure.
_FAILED_EVENTS_DIAGNOSTIC_CAP = 100


class Projector:
    """Consumes domain events and applies them to the Read_DB.

    Intended to be started as an ``asyncio`` background task on application
    startup and cancelled cleanly on shutdown. The constructor accepts the
    collaborators it needs (event bus, read repository, clock) and the retry
    policy parameters; defaults match the design's "at least 3 retries with
    >=1 second spacing" rule.
    """

    def __init__(
        self,
        event_bus: EventBus,
        read_repo: ReadRepository,
        clock: Clock,
        retry_attempts: int = 3,
        retry_delay_seconds: float = 1.0,
    ) -> None:
        if retry_attempts < 1:
            raise ValueError("retry_attempts must be >= 1")
        if retry_delay_seconds < 0:
            raise ValueError("retry_delay_seconds must be >= 0")

        self._event_bus = event_bus
        self._read_repo = read_repo
        self._clock = clock
        self._retry_attempts = retry_attempts
        self._retry_delay_seconds = retry_delay_seconds

        # In-memory diagnostic state. Latencies are stored in milliseconds so
        # they map directly onto the JSON surface exposed by the interface
        # layer (see design: ``/metrics/projection-lag``).
        self._applied_count: int = 0
        self._failed_count: int = 0
        self._latest_lag_ms: float | None = None
        self._max_lag_ms: float | None = None
        self._failed_events: Deque[dict[str, Any]] = deque(
            maxlen=_FAILED_EVENTS_DIAGNOSTIC_CAP
        )

    # ------------------------------------------------------------------
    # Public surface
    # ------------------------------------------------------------------

    @property
    def diagnostics(self) -> dict[str, Any]:
        """Return a snapshot of the projector's in-memory diagnostic state.

        The returned dict is a fresh copy on each access; callers may mutate
        it without affecting the projector. The shape is intentionally simple
        so the interface layer can serialize it directly to JSON for the
        operator-facing diagnostic surface (Requirements 9.1, 9.2, 9.5).
        """

        return {
            "applied_count": self._applied_count,
            "failed_count": self._failed_count,
            "latest_lag_ms": self._latest_lag_ms,
            "max_lag_ms": self._max_lag_ms,
            "failed_events": list(self._failed_events),
        }

    async def run(self) -> None:
        """Drain the event bus until cancelled.

        Each event is applied with retry; per-event failures are contained
        and recorded in ``failed_events`` so the consumer loop never breaks
        on a single bad event (Requirements 4.7, 9.4). On
        :class:`asyncio.CancelledError` the loop exits cleanly so the
        managing task awaits to a normal return.
        """

        try:
            async for event in self._event_bus.subscribe():
                await self._handle_one(event)
        except asyncio.CancelledError:
            logger.info("projector.cancelled")
            return

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    async def _handle_one(self, event: DomainEvent) -> None:
        """Apply a single event with retries, then record diagnostics.

        The retry loop catches broad ``Exception`` (so any transient Read_DB
        failure is retried) but deliberately lets ``asyncio.CancelledError``
        propagate so shutdown is prompt. After the configured number of
        attempts is exhausted the event is persisted to ``failed_events`` and
        the loop returns to drain the next event.
        """

        last_exc: BaseException | None = None
        for attempt in range(1, self._retry_attempts + 1):
            try:
                await self._dispatch(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_exc = exc
                logger.warning(
                    "projector.apply_failed event_type=%s event_id=%s "
                    "attempt=%d/%d error=%s",
                    type(event).__name__,
                    getattr(event, "event_id", None),
                    attempt,
                    self._retry_attempts,
                    exc,
                )
                if attempt < self._retry_attempts:
                    await asyncio.sleep(self._retry_delay_seconds)
                continue

            # Successful dispatch (including the unknown-event log-and-ignore
            # branch, which is treated as a successful drain so the consumer
            # loop keeps making progress).
            self._record_applied(event)
            return

        # Retries exhausted. Persist a terminal failure record and continue.
        await self._record_failure(event, last_exc)

    async def _dispatch(self, event: DomainEvent) -> None:
        """Route ``event`` to the appropriate Read_DB write.

        Each branch is a single repository call; the repository owns the
        SQLite transaction boundary, idempotency, and missing-link discard
        semantics, so the projector's responsibility here is just dispatch.
        """

        if isinstance(event, LinkCreated):
            await self._read_repo.upsert_link_view(
                event.short_code,
                event.long_url,
                LinkStatus.ACTIVE,
                event.occurred_at,
            )
        elif isinstance(event, LinkDeactivated):
            await self._read_repo.set_link_view_status(
                event.short_code, LinkStatus.INACTIVE
            )
        elif isinstance(event, LinkClicked):
            # ``increment_click`` is idempotent on ``event_id`` and treats a
            # missing ``link_view`` as a discard while still recording the
            # event_id in ``processed_events`` (Requirements 4.4, 4.8, 9.6).
            await self._read_repo.increment_click(
                event.short_code, event.occurred_at, event.event_id
            )
        else:
            # Unknown event type. Log and treat as a no-op so the schema can
            # evolve without breaking an in-flight projector.
            logger.warning(
                "projector.unknown_event type=%s event_id=%s",
                type(event).__name__,
                getattr(event, "event_id", None),
            )

    def _record_applied(self, event: DomainEvent) -> None:
        """Update success counters and lag diagnostics."""

        self._applied_count += 1
        lag_ms = self._compute_lag_ms(event)
        self._latest_lag_ms = lag_ms
        if self._max_lag_ms is None or lag_ms > self._max_lag_ms:
            self._max_lag_ms = lag_ms

    async def _record_failure(
        self, event: DomainEvent, error: BaseException | None
    ) -> None:
        """Persist a terminal failure and update diagnostics.

        The diagnostic counters and the in-memory ``failed_events`` deque are
        always updated, even if ``record_failed_event`` itself raises -- the
        consumer loop must keep draining (Requirements 4.7, 9.4). Errors from
        the diagnostic write are logged and swallowed.
        """

        reason = self._format_reason(error)
        short_code = getattr(event, "short_code", "")
        event_id = getattr(event, "event_id", None)
        occurred_at = event.occurred_at
        failed_at = self._clock.now()

        self._failed_count += 1
        lag_ms = self._compute_lag_ms(event, failed_at)
        self._latest_lag_ms = lag_ms
        if self._max_lag_ms is None or lag_ms > self._max_lag_ms:
            self._max_lag_ms = lag_ms

        self._failed_events.append(
            {
                "event_id": str(event_id) if event_id is not None else None,
                "event_type": type(event).__name__,
                "short_code": short_code,
                "occurred_at": occurred_at,
                "failed_at": failed_at,
                "reason": reason,
            }
        )

        try:
            await self._read_repo.record_failed_event(
                event_id=event_id if event_id is not None else "",
                short_code=short_code,
                occurred_at=occurred_at,
                failed_at=failed_at,
                reason=reason,
            )
        except Exception:  # pragma: no cover - defensive, must not break loop
            logger.exception(
                "projector.record_failed_event_persist_failed event_id=%s",
                event_id,
            )

    def _compute_lag_ms(
        self,
        event: DomainEvent,
        applied_at: datetime | None = None,
    ) -> float:
        """Return publish-to-apply latency in milliseconds.

        Clamped to a non-negative value so that clock skew or a test-supplied
        clock that returns a value before ``event.occurred_at`` cannot
        produce a negative lag.
        """

        now = applied_at if applied_at is not None else self._clock.now()
        delta_ms = (now - event.occurred_at).total_seconds() * 1000.0
        return delta_ms if delta_ms >= 0 else 0.0

    @staticmethod
    def _format_reason(error: BaseException | None) -> str:
        if error is None:
            return "unknown error"
        message = str(error).strip() or repr(error)
        return f"{type(error).__name__}: {message}"
