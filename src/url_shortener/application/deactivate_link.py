"""``DeactivateLinkHandler`` -- the command-side use case for Requirement 2.

This handler owns the deactivate-link lifecycle on the Write side of the CQRS
divide. It is invoked by the REST interface for ``POST
/links/{short_code}/deactivate`` and walks the algorithm laid out in the
design ("Application Layer -> DeactivateLinkHandler"):

1. Validate ``short_code`` format via :class:`ShortCode`.
   Format errors (``InvalidShortCodeError``) propagate so the interface
   layer can map them to HTTP 400 (Requirement 2.6).
2. Look up the link via :meth:`WriteRepository.find_by_code`. A missing
   row raises :class:`LinkNotFoundError` for HTTP 404 (Requirement 2.4).
3. If the link is already ``INACTIVE``, raise
   :class:`LinkAlreadyInactiveError` (re-exported from ``domain.link``) for
   HTTP 409 (Requirement 2.5). Crucially, this branch is reached *before*
   any write is issued so the Write_DB is left untouched.
4. Otherwise mutate the aggregate via :meth:`Link.deactivate`, persist the
   new status and ``deactivated_at`` timestamp via
   :meth:`WriteRepository.update_status`, then publish the resulting
   :class:`LinkDeactivated` event so the projector can update the Read_DB
   (Requirements 2.1, 2.7).
5. Return ``(short_code, "inactive", deactivated_at)`` for the interface to
   serialize as the 200 response (Requirement 2.3).

Aggregate identity-bearing fields (``short_code``, ``long_url``,
``created_at``) are preserved across this transition by construction:
:meth:`Link.deactivate` only mutates ``status`` and ``deactivated_at``, and
:meth:`WriteRepository.update_status` only writes those same two columns
(Requirement 2.7).

References:
    Requirements: 2.1, 2.3, 2.4, 2.5, 2.6, 2.7
    Design: "Application Layer -> DeactivateLinkHandler"
"""

from __future__ import annotations

from datetime import datetime

from url_shortener.domain.link import Link, LinkAlreadyInactiveError
from url_shortener.domain.value_objects import LinkStatus, ShortCode
from url_shortener.infrastructure.clock import Clock
from url_shortener.infrastructure.event_bus import EventBus
from url_shortener.infrastructure.write_repository import WriteRepository

__all__ = [
    "DeactivateLinkHandler",
    "LinkNotFoundError",
    # Re-exported so callers can ``except`` on a single import path.
    "LinkAlreadyInactiveError",
]


class LinkNotFoundError(LookupError):
    """Raised when a deactivate request targets a ``short_code`` not in the Write_DB.

    The REST interface maps this to HTTP 404 per Requirement 2.4. The handler
    raises this *before* issuing any mutating SQL, so the Write_DB is
    guaranteed unchanged when this error surfaces.
    """

    def __init__(self, short_code: str) -> None:
        super().__init__(f"link {short_code!r} was not found")
        self.short_code = short_code


class DeactivateLinkHandler:
    """Use-case handler for ``POST /links/{short_code}/deactivate``.

    Collaborators are injected at construction so the handler stays
    transport- and storage-agnostic and so tests can substitute fakes
    without monkey-patching.
    """

    __slots__ = ("_clock", "_write_repo", "_event_bus")

    def __init__(
        self,
        clock: Clock,
        write_repo: WriteRepository,
        event_bus: EventBus,
    ) -> None:
        self._clock = clock
        self._write_repo = write_repo
        self._event_bus = event_bus

    async def handle(self, short_code: str) -> tuple[str, str, datetime]:
        """Execute the deactivate-link use case.

        Args:
            short_code: The raw ``short_code`` string from the request path.
                Validated through :class:`ShortCode` before any I/O so a
                malformed value short-circuits with a 400-mapped exception
                without touching the Write_DB (Requirement 2.6).

        Returns:
            A ``(short_code, "inactive", deactivated_at)`` tuple suitable
            for the interface layer to render as the 200 response body
            described in Requirement 2.3.

        Raises:
            InvalidShortCodeError: When ``short_code`` does not satisfy the
                format invariant (mapped to HTTP 400, Requirement 2.6).
            LinkNotFoundError: When no row for ``short_code`` exists in the
                Write_DB (mapped to HTTP 404, Requirement 2.4).
            LinkAlreadyInactiveError: When the link's current status is
                already ``INACTIVE`` (mapped to HTTP 409, Requirement 2.5).
        """

        # Step 1 -- format validation (Requirement 2.6). Constructed before
        # any repository call so an invalid input never produces a Write_DB
        # query. ``InvalidShortCodeError`` propagates to the interface layer.
        code = ShortCode(short_code)

        # Step 2 -- existence check (Requirement 2.4). On miss, raise
        # ``LinkNotFoundError`` *without* issuing any mutating SQL so the
        # Write_DB stays unchanged.
        link: Link | None = await self._write_repo.find_by_code(code)
        if link is None:
            raise LinkNotFoundError(code.value)

        # Step 3 -- already-inactive guard (Requirement 2.5). Detected up
        # front so we never call ``link.deactivate`` (which would raise
        # ``LinkAlreadyInactiveError`` itself) and never call
        # ``update_status`` on an idempotent no-op path. The Write_DB is
        # left untouched on this branch.
        if link.status is LinkStatus.INACTIVE:
            raise LinkAlreadyInactiveError(
                f"link {code.value!r} is already inactive"
            )

        # Step 4 -- mutate, persist, publish (Requirements 2.1, 2.7).
        # ``link.deactivate`` flips ``status`` to ``INACTIVE`` and stamps
        # ``deactivated_at``; ``short_code``, ``long_url``, and
        # ``created_at`` are preserved on the aggregate. ``update_status``
        # only writes the ``status`` and ``deactivated_at`` columns, so the
        # corresponding Write_DB columns are likewise preserved.
        now = self._clock.now()
        event = link.deactivate(now)
        await self._write_repo.update_status(
            code,
            link.status,
            link.deactivated_at,
        )
        await self._event_bus.publish(event)

        # Step 5 -- return the response payload (Requirement 2.3). The
        # ``deactivated_at`` returned here is the same timestamp written to
        # the Write_DB and carried on the published event, so the interface
        # layer can serialize it directly without a re-read.
        assert link.deactivated_at is not None  # set by ``link.deactivate``
        return (code.value, LinkStatus.INACTIVE.value, link.deactivated_at)
