"""Resolve a short code to a long URL for the redirect endpoint.

The :class:`ResolveShortCodeHandler` is the read-side use case behind
``GET /{short_code}``. It validates the short-code format, looks up the
current ``link_view`` row in the Read_DB, and -- on a successful resolution
-- publishes a :class:`LinkClicked` event so the projector can advance the
analytics counters asynchronously.

The handler is intentionally narrow: it returns ``(long_url,
click_event_published)`` to the interface layer, which is responsible for
mapping that to an HTTP 302 with the appropriate ``Location`` header. All
error cases surface as exceptions so the interface layer can map them to
status codes uniformly:

================================  =============================  ====
Condition                         Exception                      HTTP
================================  =============================  ====
short_code fails format check     ``InvalidShortCodeError``      400
Read_DB unavailable / timeout     ``ReadDbUnavailableError``     503
link_view row missing             ``LinkNotFoundError``          404
link_view row is INACTIVE         ``LinkInactiveError``          410
================================  =============================  ====

Per Requirement 3.3, a publish failure (timeout, exception) MUST NOT
prevent the redirect from being returned. The handler honours this by
calling :meth:`EventBus.await_publish` (which already converts a 2-second
timeout into ``False``) and by catching any other exception during publish:
both paths are logged and surface to the caller as
``click_event_published == False`` so the redirect can still be served.

References:
    Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8
    Design: "ResolveShortCodeHandler" section
"""

from __future__ import annotations

import logging
from uuid import uuid4

from url_shortener.domain.events import LinkClicked
from url_shortener.domain.value_objects import (
    InvalidShortCodeError,  # re-exported for convenience # noqa: F401
    LinkStatus,
    ShortCode,
)
from url_shortener.infrastructure.clock import Clock
from url_shortener.infrastructure.event_bus import EventBus
from url_shortener.infrastructure.read_repository import (
    ReadDbUnavailableError,  # re-exported for convenience # noqa: F401
    ReadRepository,
)

__all__ = [
    "LinkNotFoundError",
    "LinkInactiveError",
    "ResolveShortCodeHandler",
]


logger = logging.getLogger(__name__)


# Bound for ``EventBus.await_publish`` from Requirement 3.3.
_PUBLISH_TIMEOUT_SECONDS: float = 2.0


class LinkNotFoundError(LookupError):
    """No ``link_view`` row exists for the requested short code (HTTP 404).

    Defined locally so the resolve use case has an exception type that is
    decoupled from the deactivate-link command path. The interface layer
    maps both this and any equivalent command-side ``LinkNotFoundError`` to
    HTTP 404 with the standard error envelope.
    """

    def __init__(self, short_code: str) -> None:
        super().__init__(f"link not found for short_code={short_code!r}")
        self.short_code = short_code


class LinkInactiveError(RuntimeError):
    """The ``link_view`` exists but is INACTIVE (HTTP 410, gone).

    Per Requirement 3.5 the redirect path must distinguish "never existed"
    (404) from "was deactivated" (410); this exception carries the short
    code so the interface layer can render that distinction in the JSON
    error envelope.
    """

    def __init__(self, short_code: str) -> None:
        super().__init__(f"link is inactive for short_code={short_code!r}")
        self.short_code = short_code


class ResolveShortCodeHandler:
    """Use case behind ``GET /{short_code}``.

    Collaborators are injected so tests can substitute fakes:

    * ``read_repo`` -- the Read_DB repository (read-only access).
    * ``event_bus`` -- the in-process bus used to emit ``LinkClicked``.
    * ``clock`` -- supplies the ``occurred_at`` timestamp for the event.

    The handler holds no state of its own; one instance is sufficient for
    the lifetime of the process.
    """

    def __init__(
        self,
        read_repo: ReadRepository,
        event_bus: EventBus,
        clock: Clock,
    ) -> None:
        self._read_repo = read_repo
        self._event_bus = event_bus
        self._clock = clock

    async def handle(
        self,
        short_code: str,
        request_metadata: dict | None = None,
    ) -> tuple[str, bool]:
        """Resolve ``short_code`` to its long URL and emit ``LinkClicked``.

        Returns a tuple ``(long_url, click_event_published)`` where the
        boolean indicates whether the ``LinkClicked`` event was accepted by
        the bus before the 2-second publish budget elapsed (Requirement 3.3).
        The redirect MUST be returned regardless of the boolean's value;
        callers should log a warning when it is ``False`` but still serve
        the 302.
        """

        # 1. Validate format first: bad format short-circuits before the
        #    Read_DB is touched (Requirement 3.7).
        code = ShortCode(short_code)

        # 2. Look up the link_view row. ``find_link_view`` already enforces
        #    the 1-second read budget and raises ``ReadDbUnavailableError``
        #    on timeout / connection failure (Requirement 3.8); we let that
        #    propagate so the interface layer can map it to HTTP 503.
        view = await self._read_repo.find_link_view(code)

        # 3. Missing -> 404 (Requirement 3.4).
        if view is None:
            raise LinkNotFoundError(code.value)

        # 4. Inactive -> 410 (Requirement 3.5).
        if view.status is LinkStatus.INACTIVE:
            raise LinkInactiveError(code.value)

        # 5. Build the redirect target *before* publishing so that, if the
        #    publish raises, we still have the URL ready to return
        #    (Requirement 3.2 / 3.3).
        long_url = view.long_url

        # 6. Emit the LinkClicked event, bounded by the 2-second budget.
        #    A timeout or any unexpected exception is logged and reported
        #    as ``False``; the redirect is still returned (Requirement 3.3).
        event = LinkClicked(
            event_id=uuid4(),
            occurred_at=self._clock.now(),
            short_code=code.value,
            request_metadata=dict(request_metadata) if request_metadata else {},
        )

        click_event_published = False
        try:
            click_event_published = await self._event_bus.await_publish(
                event, timeout=_PUBLISH_TIMEOUT_SECONDS
            )
            if not click_event_published:
                logger.warning(
                    "resolve_short_code.publish_timeout short_code=%s event_id=%s",
                    code.value,
                    event.event_id,
                )
        except Exception as exc:  # pragma: no cover - defensive
            # ``await_publish`` already swallows TimeoutError, but any other
            # bus failure (e.g. a closed queue during shutdown) must not
            # break the redirect path. Log with the short code and reason
            # per Requirement 3.3 and continue with the 302.
            logger.warning(
                "resolve_short_code.publish_failed short_code=%s event_id=%s reason=%s",
                code.value,
                event.event_id,
                exc,
            )
            click_event_published = False

        return long_url, click_event_published
