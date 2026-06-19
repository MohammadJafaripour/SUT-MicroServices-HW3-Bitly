"""Unit tests for :class:`GetAnalyticsHandler`.

The handler is the use-case behind ``GET /links/{short_code}/analytics``.
These tests cover the four behaviours from the design and Requirement 5:

* Bad short_code format short-circuits before any Read_DB lookup
  (Req 5.5).
* Missing ``link_view`` row → :class:`LinkNotFoundError` (HTTP 404, Req 5.3).
* Present ``link_view`` with no projected clicks projects as
  ``click_count=0`` / ``last_clicked_at=None`` (Req 5.4).
* Success path returns the analytics payload required by Req 5.1, with
  ``status`` rendered as the lifecycle string the JSON envelope expects.

Validates: Requirements 5.1, 5.3, 5.4, 5.5
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from url_shortener.application.get_analytics import (
    GetAnalyticsHandler,
    LinkNotFoundError,
)
from url_shortener.domain.value_objects import (
    InvalidShortCodeError,
    LinkStatus,
)
from url_shortener.infrastructure.read_repository import AnalyticsView


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class TripwireReadRepo:
    """Read repo stub that fails the test if any method is invoked."""

    async def find_analytics(self, code):  # pragma: no cover - asserted not called
        raise AssertionError(
            "find_analytics must not be called for invalid short_code format"
        )


class StaticReadRepo:
    """Returns a single configured ``AnalyticsView`` (or ``None``)."""

    def __init__(self, view: AnalyticsView | None) -> None:
        self._view = view
        self.calls: list[str] = []

    async def find_analytics(self, code) -> AnalyticsView | None:
        self.calls.append(str(code))
        return self._view


# ---------------------------------------------------------------------------
# Format validation (Req 5.5)
# ---------------------------------------------------------------------------


class TestAnalyticsValidation:
    """Bad short_code format short-circuits before any Read_DB call."""

    @pytest.mark.parametrize(
        "bad_code",
        [
            "",
            "abc",  # too short
            "abcdefghijk",  # too long (11)
            "abc-def",
            "abc def",
        ],
    )
    async def test_invalid_format_raises_without_read_db_call(
        self, bad_code: str
    ) -> None:
        repo = TripwireReadRepo()
        handler = GetAnalyticsHandler(read_repository=repo)

        with pytest.raises(InvalidShortCodeError):
            await handler.handle(bad_code)


# ---------------------------------------------------------------------------
# Not found (Req 5.3)
# ---------------------------------------------------------------------------


class TestAnalyticsNotFound:
    async def test_missing_link_raises_link_not_found_error(self) -> None:
        repo = StaticReadRepo(view=None)
        handler = GetAnalyticsHandler(read_repository=repo)

        with pytest.raises(LinkNotFoundError) as exc_info:
            await handler.handle("missing1")

        assert exc_info.value.short_code == "missing1"
        # The handler did query the Read_DB before raising.
        assert repo.calls == ["missing1"]


# ---------------------------------------------------------------------------
# Zero-click default (Req 5.4)
# ---------------------------------------------------------------------------


class TestAnalyticsZeroClickDefault:
    """No projected clicks → ``click_count=0`` / ``last_clicked_at=None``."""

    async def test_zero_click_link_returns_zero_count_and_none_timestamp(
        self,
    ) -> None:
        # The Read_DB's LEFT JOIN is responsible for projecting missing
        # analytics rows as count=0/None; the handler MUST forward those
        # defaults verbatim so callers don't need to special-case them.
        view = AnalyticsView(
            short_code="zerocl1",
            long_url="https://example.com/zero",
            status=LinkStatus.ACTIVE,
            click_count=0,
            last_clicked_at=None,
        )
        repo = StaticReadRepo(view=view)
        handler = GetAnalyticsHandler(read_repository=repo)

        result = await handler.handle("zerocl1")

        assert result == {
            "short_code": "zerocl1",
            "long_url": "https://example.com/zero",
            "status": "active",
            "click_count": 0,
            "last_clicked_at": None,
        }


# ---------------------------------------------------------------------------
# Success path (Req 5.1)
# ---------------------------------------------------------------------------


class TestAnalyticsSuccess:
    async def test_returns_full_analytics_payload(self) -> None:
        last_clicked = datetime(2025, 6, 1, 9, 30, 0, tzinfo=timezone.utc)
        view = AnalyticsView(
            short_code="busy123",
            long_url="https://example.com/busy",
            status=LinkStatus.ACTIVE,
            click_count=42,
            last_clicked_at=last_clicked,
        )
        repo = StaticReadRepo(view=view)
        handler = GetAnalyticsHandler(read_repository=repo)

        result = await handler.handle("busy123")

        # Req 5.1: payload must contain short_code, long_url, status,
        # click_count, last_clicked_at -- nothing more, nothing less.
        assert result == {
            "short_code": "busy123",
            "long_url": "https://example.com/busy",
            "status": "active",
            "click_count": 42,
            "last_clicked_at": last_clicked,
        }

    async def test_inactive_link_status_is_serialized_as_inactive(self) -> None:
        # Lifecycle status is rendered as the wire string (``"inactive"``)
        # so the interface layer can serialize it directly to JSON.
        view = AnalyticsView(
            short_code="goneABC",
            long_url="https://example.com/gone",
            status=LinkStatus.INACTIVE,
            click_count=7,
            last_clicked_at=datetime(2025, 5, 1, 0, 0, 0, tzinfo=timezone.utc),
        )
        repo = StaticReadRepo(view=view)
        handler = GetAnalyticsHandler(read_repository=repo)

        result = await handler.handle("goneABC")

        assert result["status"] == "inactive"
