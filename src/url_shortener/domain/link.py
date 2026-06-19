"""The :class:`Link` aggregate.

A :class:`Link` is the authoritative domain entity owned by the Write side of
the CQRS divide. It encapsulates a short-code → long-URL mapping plus the
active/inactive lifecycle status and the timestamps describing when each
transition occurred.

The aggregate is modeled as a mutable dataclass: ``deactivate`` flips the
``status`` field in place and stamps ``deactivated_at``. This matches the
design's ``link.deactivate(now)`` API and keeps the application-layer
``DeactivateLinkHandler`` ergonomic. Invariance of identity-bearing fields
(``short_code``, ``long_url``, ``created_at``) on deactivation is enforced by
construction: those fields are never written to outside ``__init__`` /
``Link.create``.

Mapping to acceptance criteria:

- :meth:`Link.create` produces an ``ACTIVE`` link and a matching
  :class:`LinkCreated` event (Requirements 1.1, 2.1).
- :meth:`Link.deactivate` flips status to ``INACTIVE``, records
  ``deactivated_at``, and emits a :class:`LinkDeactivated` event
  (Requirements 2.1, 2.7).
- Re-deactivating an already-inactive link raises
  :class:`LinkAlreadyInactiveError` so the handler can map it to HTTP 409
  (Requirement 2.5).
- ``short_code``, ``long_url``, and ``created_at`` are preserved across the
  deactivate transition (Requirement 2.7).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from uuid import UUID, uuid4

from .events import LinkCreated, LinkDeactivated
from .value_objects import LinkStatus, LongURL, ShortCode

__all__ = [
    "Link",
    "LinkAlreadyInactiveError",
]


class LinkAlreadyInactiveError(ValueError):
    """Raised when :meth:`Link.deactivate` is called on a link that is already inactive.

    The application layer maps this to HTTP 409 (see Requirement 2.5 and the
    ``DeactivateLinkHandler`` design).
    """


@dataclass(slots=True)
class Link:
    """The Link aggregate root.

    Attributes:
        short_code: The unique alphanumeric identifier for the link. Immutable
            for the lifetime of the aggregate.
        long_url: The destination URL the short code resolves to. Immutable
            for the lifetime of the aggregate.
        status: The current lifecycle status (``ACTIVE`` or ``INACTIVE``).
        created_at: UTC timestamp captured when the link was created.
            Immutable for the lifetime of the aggregate.
        deactivated_at: UTC timestamp captured when the link transitioned to
            ``INACTIVE``; ``None`` while the link is active.
    """

    short_code: ShortCode
    long_url: LongURL
    status: LinkStatus
    created_at: datetime
    deactivated_at: Optional[datetime] = field(default=None)

    @classmethod
    def create(
        cls,
        short_code: ShortCode,
        long_url: LongURL,
        now: datetime,
    ) -> tuple["Link", LinkCreated]:
        """Construct a fresh active link and the matching domain event.

        Args:
            short_code: The generated short code value object.
            long_url: The validated destination URL value object.
            now: The UTC creation timestamp; used both as ``created_at`` on the
                aggregate and as ``occurred_at`` on the emitted event.

        Returns:
            A tuple ``(link, event)`` where ``link.status`` is ``ACTIVE`` and
            ``event`` carries plain-string copies of ``short_code`` and
            ``long_url`` ready to traverse the in-process event bus.
        """
        link = cls(
            short_code=short_code,
            long_url=long_url,
            status=LinkStatus.ACTIVE,
            created_at=now,
            deactivated_at=None,
        )
        event = LinkCreated(
            event_id=uuid4(),
            occurred_at=now,
            short_code=short_code.value,
            long_url=long_url.value,
        )
        return link, event

    def deactivate(self, now: datetime) -> LinkDeactivated:
        """Flip this link's status to ``INACTIVE`` and emit the matching event.

        Args:
            now: The UTC deactivation timestamp; recorded on the aggregate as
                ``deactivated_at`` and on the event as ``occurred_at``.

        Returns:
            The :class:`LinkDeactivated` event for the projector to consume.

        Raises:
            LinkAlreadyInactiveError: When the link's status is already
                ``INACTIVE``. ``short_code``, ``long_url``, ``created_at`` and
                the existing ``deactivated_at`` are left untouched in this
                case so the application layer can safely map the error to a
                client response without rolling back state.
        """
        if self.status is LinkStatus.INACTIVE:
            raise LinkAlreadyInactiveError(
                f"link {self.short_code.value!r} is already inactive"
            )

        # Identity-bearing fields (short_code, long_url, created_at) are
        # deliberately not touched here. Only the lifecycle fields move.
        self.status = LinkStatus.INACTIVE
        self.deactivated_at = now

        return LinkDeactivated(
            event_id=uuid4(),
            occurred_at=now,
            short_code=self.short_code.value,
        )
