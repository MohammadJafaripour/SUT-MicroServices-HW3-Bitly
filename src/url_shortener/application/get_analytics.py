"""``GetAnalyticsHandler`` -- the view-click-analytics use case.

Implements the read-side flow described in the design's
"Application Layer -> GetAnalyticsHandler" section:

1. Validate the user-supplied ``short_code`` via the
   :class:`~url_shortener.domain.value_objects.ShortCode` value object.
   Any :class:`InvalidShortCodeError` propagates so the interface layer
   can map it to HTTP 400 *before* any Read_DB lookup happens
   (Requirement 5.5).
2. Query the Read_DB through :meth:`ReadRepository.find_analytics`,
   which is already bounded by the 1-second statement budget and joins
   ``link_view`` with ``analytics`` so a missing analytics row surfaces
   as ``click_count=0`` / ``last_clicked_at=None`` (Requirements 5.4,
   5.6). On timeout / connection failure
   :class:`ReadDbUnavailableError` propagates for HTTP 503.
3. When no ``link_view`` row exists for the code, raise
   :class:`LinkNotFoundError` so the interface layer can map it to HTTP
   404 (Requirement 5.3).
4. Otherwise return the analytics payload required by Requirement 5.1:
   ``{short_code, long_url, status, click_count, last_clicked_at}``,
   where ``status`` is the string lifecycle value (``"active"`` /
   ``"inactive"``) and ``last_clicked_at`` is a UTC :class:`datetime`
   or ``None``.

The Query_API path defined here only ever touches the Read_DB
(Requirement 5.2 / 6.5); it never reaches into the Write_DB.

References:
    Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6
    Design: "Components and Interfaces -> Application Layer ->
            GetAnalyticsHandler"
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from url_shortener.domain.value_objects import ShortCode
from url_shortener.infrastructure.read_repository import ReadRepository

__all__ = [
    "GetAnalyticsHandler",
    "LinkNotFoundError",
]


class LinkNotFoundError(LookupError):
    """Raised when no ``link_view`` row exists for the requested short code.

    The interface layer maps this to HTTP 404 (Requirement 5.3). It is
    defined locally here to keep this handler's import surface narrow; a
    later refactor can promote it to a shared application-layer module
    (for example ``application/errors.py``) once other handlers need to
    raise the same error.
    """

    def __init__(self, short_code: str) -> None:
        super().__init__(f"link not found: {short_code!r}")
        self.short_code = short_code


class GetAnalyticsHandler:
    """Use-case handler for ``GET /links/{short_code}/analytics``.

    The handler is a stateless coordinator: it owns no mutable state of
    its own and delegates every side effect (Read_DB I/O) to the injected
    :class:`ReadRepository`. This keeps the unit under test trivially
    mockable and matches the design's Clean Architecture boundaries.

    Args:
        read_repository: Source of analytics views from the Read_DB.
            Already enforces the 1-second statement budget required by
            Requirement 5.6 and raises
            :class:`~url_shortener.infrastructure.read_repository.ReadDbUnavailableError`
            on timeout or connection failure.
    """

    __slots__ = ("_read_repository",)

    def __init__(self, read_repository: ReadRepository) -> None:
        self._read_repository = read_repository

    async def handle(self, short_code: str) -> dict[str, Any]:
        """Return the analytics payload for ``short_code``.

        Args:
            short_code: The user-supplied short code. Validated through
                :class:`ShortCode` before any Read_DB lookup happens.

        Returns:
            A dict shaped as the response body required by Requirement
            5.1::

                {
                    "short_code": str,
                    "long_url": str,
                    "status": "active" | "inactive",
                    "click_count": int,        # 0 when no clicks projected
                    "last_clicked_at": datetime | None,  # None when no clicks
                }

        Raises:
            InvalidShortCodeError: When ``short_code`` fails the
                :class:`ShortCode` invariants. The interface layer maps
                this to HTTP 400 (Requirement 5.5) and the failure
                short-circuits before any Read_DB call.
            LinkNotFoundError: When no ``link_view`` row exists for the
                code. The interface layer maps this to HTTP 404
                (Requirement 5.3).
            ReadDbUnavailableError: When the Read_DB is unreachable or
                the lookup exceeds the 1-second budget. The interface
                layer maps this to HTTP 503 (Requirement 5.6).
        """
        # Step 1 -- validate the short code first so a malformed code
        # never triggers a Read_DB query (Requirement 5.5: "without
        # performing a Read_DB lookup").
        code = ShortCode(short_code)

        # Step 2 -- bounded read against the Read_DB. ``find_analytics``
        # already wraps the query in the 1-second budget and translates
        # timeouts / operational errors into ``ReadDbUnavailableError``,
        # which we let propagate for the 503 mapping.
        view = await self._read_repository.find_analytics(code)

        # Step 3 -- absent ``link_view`` row maps to 404 (Requirement
        # 5.3). A present ``link_view`` with no projected clicks comes
        # back from the LEFT JOIN as ``click_count=0`` /
        # ``last_clicked_at=None`` (Requirement 5.4) so we do not need to
        # special-case the analytics row here.
        if view is None:
            raise LinkNotFoundError(code.value)

        # Step 4 -- shape the response body required by Requirement 5.1.
        # ``status`` is emitted as the string lifecycle value so the
        # interface layer can serialise it directly without re-mapping.
        last_clicked_at: datetime | None = view.last_clicked_at
        return {
            "short_code": view.short_code,
            "long_url": view.long_url,
            "status": view.status.value,
            "click_count": view.click_count,
            "last_clicked_at": last_clicked_at,
        }
