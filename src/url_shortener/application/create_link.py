"""``CreateLinkHandler`` -- the create-short-link use case.

Implements the write-side flow described in the design's
"Application Layer -> CreateLinkHandler" section:

1. Validate the user-supplied ``long_url`` via the :class:`LongURL` value
   object. Any :class:`InvalidLongURLError` propagates so the interface
   layer can map it to HTTP 400 (Requirement 1.5: format validation
   precedes payload-size validation).
2. Drive a bounded retry loop (max 5 attempts) over freshly generated
   short codes. Each iteration constructs the :class:`Link` aggregate via
   :meth:`Link.create` and tries :meth:`WriteRepository.insert_link`; on
   :class:`ShortCodeCollisionError` the loop iterates with a new code
   (Requirement 1.3).
3. After 5 consecutive collisions, raise
   :class:`ShortCodeGenerationError` so the interface layer can map it to
   HTTP 500 (Requirement 1.3 second sentence).
4. On the first successful insert, publish the :class:`LinkCreated` event
   produced by :meth:`Link.create` to the event bus and return
   ``(short_code, full_url)``. ``full_url`` is built from the configured
   ``base_url`` so the interface response contains the full short link
   per Requirement 1.2.

References:
    Requirements: 1.1, 1.2, 1.3, 1.5
    Design: "Components and Interfaces -> Application Layer -> CreateLinkHandler"
"""

from __future__ import annotations

from url_shortener.domain.link import Link
from url_shortener.domain.value_objects import LongURL
from url_shortener.infrastructure.clock import Clock
from url_shortener.infrastructure.event_bus import EventBus
from url_shortener.infrastructure.short_code_generator import ShortCodeGenerator
from url_shortener.infrastructure.write_repository import (
    ShortCodeCollisionError,
    WriteRepository,
)

__all__ = [
    "CreateLinkHandler",
    "ShortCodeGenerationError",
]


# Maximum number of fresh short codes the handler will try before giving up.
# Per Requirement 1.3 the API returns HTTP 500 after this many collisions.
_MAX_ATTEMPTS: int = 5


class ShortCodeGenerationError(RuntimeError):
    """Raised after :data:`_MAX_ATTEMPTS` consecutive short-code collisions.

    The interface layer maps this to HTTP 500 per Requirement 1.3. It is a
    :class:`RuntimeError` rather than a :class:`ValueError` because it
    indicates an exhausted retry budget against the Write_DB rather than
    bad client input.
    """

    def __init__(self, attempts: int = _MAX_ATTEMPTS) -> None:
        super().__init__(
            f"failed to generate a unique short_code after {attempts} attempts"
        )
        self.attempts = attempts


class CreateLinkHandler:
    """Use-case handler for ``POST /links``.

    The handler is a stateless coordinator: it owns no mutable state of
    its own and delegates every side effect (clock reads, code generation,
    persistence, event publishing) to the injected collaborators. This
    keeps the unit under test trivially mockable and matches the design's
    Clean Architecture boundaries.

    Args:
        clock: Source of UTC ``datetime`` values used as ``created_at`` on
            the new :class:`Link` and as ``occurred_at`` on the emitted
            :class:`~url_shortener.domain.events.LinkCreated` event.
        short_code_generator: Produces fresh
            :class:`~url_shortener.domain.value_objects.ShortCode` values
            on each retry attempt.
        write_repository: Persists the new :class:`Link` aggregate in the
            Write_DB; raises :class:`ShortCodeCollisionError` on a
            primary-key collision.
        event_bus: In-process bus the handler publishes
            :class:`~url_shortener.domain.events.LinkCreated` to after a
            successful commit, so the projector can populate the Read_DB.
        base_url: External base URL the short link is exposed at (for
            example ``"https://short.example"``). Used to build the
            ``full_url`` returned to the caller. Any trailing slash is
            stripped before concatenation.
    """

    __slots__ = (
        "_clock",
        "_short_code_generator",
        "_write_repository",
        "_event_bus",
        "_base_url",
    )

    def __init__(
        self,
        clock: Clock,
        short_code_generator: ShortCodeGenerator,
        write_repository: WriteRepository,
        event_bus: EventBus,
        base_url: str,
    ) -> None:
        self._clock = clock
        self._short_code_generator = short_code_generator
        self._write_repository = write_repository
        self._event_bus = event_bus
        # Normalise once at construction so each request avoids the work
        # and the format of the returned ``full_url`` is stable.
        self._base_url = base_url.rstrip("/")

    async def handle(self, long_url: str) -> tuple[str, str]:
        """Create a new short link.

        Args:
            long_url: The user-supplied destination URL. Validated through
                :class:`LongURL` before any persistence work happens.

        Returns:
            A tuple ``(short_code, full_url)`` where ``short_code`` is the
            7-10 character identifier persisted in the Write_DB and
            ``full_url`` is ``f"{base_url}/{short_code}"`` ready to return
            in the HTTP 201 response.

        Raises:
            InvalidLongURLError: When ``long_url`` fails the
                :class:`LongURL` invariants. The interface layer maps this
                to HTTP 400 (Requirement 1.5).
            ShortCodeGenerationError: When :data:`_MAX_ATTEMPTS`
                consecutive freshly generated short codes all collide
                with existing rows in the Write_DB. The interface layer
                maps this to HTTP 500 (Requirement 1.3).
        """
        # Step 1 -- validate the URL first so a malformed payload never
        # touches the Write_DB. Letting ``InvalidLongURLError`` propagate
        # keeps the validation-then-size ordering required by 1.5.
        validated_long_url = LongURL(long_url)

        # Step 2 -- bounded retry loop. ``Link.create`` is pure, so we can
        # safely re-run it with each new short code without polluting any
        # repository state. Only the ``insert_link`` call has side effects.
        for _ in range(_MAX_ATTEMPTS):
            short_code = self._short_code_generator.generate()
            now = self._clock.now()
            link, event = Link.create(
                short_code=short_code,
                long_url=validated_long_url,
                now=now,
            )
            try:
                await self._write_repository.insert_link(link)
            except ShortCodeCollisionError:
                # Try the next freshly generated code. Per Requirement 1.3
                # the loop continues until either a code commits or the
                # attempt budget is exhausted.
                continue

            # Step 3 -- publish the event only after the Write_DB commit
            # succeeded. Doing it inside the ``try`` block would risk
            # publishing a phantom ``LinkCreated`` for a row that never
            # made it to disk.
            await self._event_bus.publish(event)

            short_code_value = short_code.value
            full_url = f"{self._base_url}/{short_code_value}"
            return short_code_value, full_url

        # Step 4 -- attempt budget exhausted; surface the failure so the
        # interface layer can produce the 500 response from Requirement 1.3.
        raise ShortCodeGenerationError()
