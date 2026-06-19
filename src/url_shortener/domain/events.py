"""Domain events for the URL shortener.

These events are simple, immutable data envelopes carried on the in-process
EventBus from command handlers to the read-side projector. They intentionally
use plain ``str`` for ``short_code`` / ``long_url`` rather than the
``ShortCode`` / ``LongURL`` value objects so that events stay decoupled from
domain validation concerns and remain trivial to serialize / inspect.

Each event carries:

* ``event_id`` -- a UUID generated at emission time, used by the projector for
  idempotent application (Requirement 4.8 / 9.6).
* ``occurred_at`` -- the UTC timestamp the event represents, used by the read
  model when computing ``last_clicked_at`` with ``MAX(...)`` semantics
  (Requirement 4.6).

The base ``DomainEvent`` and all concrete events are frozen dataclasses, so
instances are hashable and effectively immutable once constructed.

References:
    Requirements: 1.4, 2.2, 3.2, 4.8, 9.6
    Design: "Domain Events" section
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID


@dataclass(frozen=True)
class DomainEvent:
    """Base type for all domain events.

    Concrete subclasses inherit ``event_id`` and ``occurred_at`` and add their
    own payload fields. Both base fields are required; callers (command
    handlers, the projector, tests) are expected to supply them explicitly so
    that emission time and identity remain auditable.
    """

    event_id: UUID
    occurred_at: datetime


@dataclass(frozen=True)
class LinkCreated(DomainEvent):
    """Emitted by ``CreateLinkHandler`` after a link is durably written.

    The projector consumes this event to populate ``link_view`` and seed an
    ``analytics`` row with a zero click count (Requirements 1.4, 4.1, 9.6).
    """

    short_code: str
    long_url: str


@dataclass(frozen=True)
class LinkDeactivated(DomainEvent):
    """Emitted by ``DeactivateLinkHandler`` after a link's status flips to inactive.

    The projector consumes this event to update ``link_view.status`` to
    ``inactive`` while preserving historical analytics data (Requirements 2.2,
    4.1, 2.7).
    """

    short_code: str


@dataclass(frozen=True)
class LinkClicked(DomainEvent):
    """Emitted by ``ResolveShortCodeHandler`` after a successful redirect.

    ``request_metadata`` carries whatever the redirect handler captured at the
    edge (e.g. user-agent, IP, referer). It is intentionally typed as a plain
    ``dict`` because its shape is not part of the domain contract; the
    projector only needs ``event_id``, ``occurred_at`` and ``short_code`` to
    advance the analytics row (Requirements 3.2, 4.6, 4.8).
    """

    short_code: str
    request_metadata: dict[str, Any] = field(default_factory=dict)


__all__ = [
    "DomainEvent",
    "LinkCreated",
    "LinkDeactivated",
    "LinkClicked",
]
