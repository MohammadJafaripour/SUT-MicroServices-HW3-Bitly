"""Clock abstraction for the URL Shortener.

The :class:`Clock` exists so application code never reads the system clock
directly. Tests can substitute a deterministic implementation (or a stub
that exposes a fixed instant) without monkey-patching ``datetime``.

Mapping to acceptance criteria:

- ``Clock.now()`` returns a timezone-aware UTC ``datetime`` used as the
  ``created_at`` for new ``Link`` records (Requirement 1.1) and as the
  ``occurred_at`` for emitted domain events (Requirement 1.3 / 9.6).
"""

from __future__ import annotations

from datetime import datetime, timezone

__all__ = ["Clock"]


class Clock:
    """A thin wrapper around the wall clock, returning UTC instants.

    Instances are stateless and cheap to construct; callers typically create
    one at composition time and inject it into handlers and the projector.
    Tests can subclass and override :meth:`now` to return a deterministic
    value.
    """

    def now(self) -> datetime:
        """Return the current UTC time as a timezone-aware ``datetime``."""
        return datetime.now(tz=timezone.utc)
