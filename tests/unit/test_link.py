"""Unit tests for the :class:`Link` aggregate.

Covers the happy path of ``Link.create`` and ``link.deactivate`` as well as
the ``LinkAlreadyInactiveError`` re-deactivation guard. Identity-bearing
fields (``short_code``, ``long_url``, ``created_at``) are checked for
preservation across the deactivation transition.

Validates: Requirements 1.1, 2.5, 2.7
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from url_shortener.domain.events import LinkCreated, LinkDeactivated
from url_shortener.domain.link import Link, LinkAlreadyInactiveError
from url_shortener.domain.value_objects import LinkStatus, LongURL, ShortCode


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def short_code() -> ShortCode:
    return ShortCode("abc1234")


@pytest.fixture
def long_url() -> LongURL:
    return LongURL("https://example.com/path")


@pytest.fixture
def created_at() -> datetime:
    # Fixed UTC instant so timestamp comparisons in tests are deterministic.
    return datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def deactivated_at(created_at: datetime) -> datetime:
    # Ten minutes after creation; chosen to be distinguishable from
    # ``created_at`` in equality checks.
    return created_at + timedelta(minutes=10)


# ---------------------------------------------------------------------------
# Link.create -- happy path (Req 1.1)
# ---------------------------------------------------------------------------


class TestLinkCreate:
    def test_returns_active_link_with_supplied_fields(
        self,
        short_code: ShortCode,
        long_url: LongURL,
        created_at: datetime,
    ) -> None:
        link, _ = Link.create(short_code, long_url, created_at)

        assert link.short_code is short_code
        assert link.long_url is long_url
        assert link.status is LinkStatus.ACTIVE
        assert link.created_at == created_at
        assert link.deactivated_at is None

    def test_emits_link_created_event_matching_aggregate(
        self,
        short_code: ShortCode,
        long_url: LongURL,
        created_at: datetime,
    ) -> None:
        _, event = Link.create(short_code, long_url, created_at)

        assert isinstance(event, LinkCreated)
        # Events carry plain strings, not value objects, per ``events.py`` docstring.
        assert event.short_code == short_code.value
        assert event.long_url == long_url.value
        assert event.occurred_at == created_at
        assert isinstance(event.event_id, UUID)

    def test_distinct_calls_produce_distinct_event_ids(
        self,
        short_code: ShortCode,
        long_url: LongURL,
        created_at: datetime,
    ) -> None:
        # Each emission gets a fresh UUID so the projector can deduplicate.
        _, event_a = Link.create(short_code, long_url, created_at)
        _, event_b = Link.create(short_code, long_url, created_at)
        assert event_a.event_id != event_b.event_id


# ---------------------------------------------------------------------------
# Link.deactivate -- happy path (Req 2.7)
# ---------------------------------------------------------------------------


class TestLinkDeactivate:
    def test_flips_status_and_records_timestamp(
        self,
        short_code: ShortCode,
        long_url: LongURL,
        created_at: datetime,
        deactivated_at: datetime,
    ) -> None:
        link, _ = Link.create(short_code, long_url, created_at)

        link.deactivate(deactivated_at)

        assert link.status is LinkStatus.INACTIVE
        assert link.deactivated_at == deactivated_at

    def test_preserves_identity_fields_across_deactivation(
        self,
        short_code: ShortCode,
        long_url: LongURL,
        created_at: datetime,
        deactivated_at: datetime,
    ) -> None:
        # Req 2.7: short_code, long_url, and creation timestamp must be
        # preserved when a link is deactivated.
        link, _ = Link.create(short_code, long_url, created_at)

        link.deactivate(deactivated_at)

        assert link.short_code is short_code
        assert link.long_url is long_url
        assert link.created_at == created_at

    def test_emits_link_deactivated_event(
        self,
        short_code: ShortCode,
        long_url: LongURL,
        created_at: datetime,
        deactivated_at: datetime,
    ) -> None:
        link, _ = Link.create(short_code, long_url, created_at)

        event = link.deactivate(deactivated_at)

        assert isinstance(event, LinkDeactivated)
        assert event.short_code == short_code.value
        assert event.occurred_at == deactivated_at
        assert isinstance(event.event_id, UUID)


# ---------------------------------------------------------------------------
# Link.deactivate -- already-inactive guard (Req 2.5)
# ---------------------------------------------------------------------------


class TestLinkDeactivateAlreadyInactive:
    def test_second_deactivation_raises(
        self,
        short_code: ShortCode,
        long_url: LongURL,
        created_at: datetime,
        deactivated_at: datetime,
    ) -> None:
        link, _ = Link.create(short_code, long_url, created_at)
        link.deactivate(deactivated_at)

        with pytest.raises(LinkAlreadyInactiveError):
            link.deactivate(deactivated_at + timedelta(minutes=1))

    def test_state_unchanged_after_failed_redeactivation(
        self,
        short_code: ShortCode,
        long_url: LongURL,
        created_at: datetime,
        deactivated_at: datetime,
    ) -> None:
        # Req 2.5: a 409 must not mutate state. The aggregate must therefore
        # leave deactivated_at and status intact when the guard fires.
        link, _ = Link.create(short_code, long_url, created_at)
        link.deactivate(deactivated_at)

        second_attempt_at = deactivated_at + timedelta(minutes=1)
        with pytest.raises(LinkAlreadyInactiveError):
            link.deactivate(second_attempt_at)

        assert link.status is LinkStatus.INACTIVE
        assert link.deactivated_at == deactivated_at  # not overwritten
        assert link.short_code is short_code
        assert link.long_url is long_url
        assert link.created_at == created_at

    def test_error_message_mentions_short_code(
        self,
        short_code: ShortCode,
        long_url: LongURL,
        created_at: datetime,
        deactivated_at: datetime,
    ) -> None:
        # The application layer surfaces this error to the client as 409;
        # including the short_code in the message keeps logs actionable.
        link, _ = Link.create(short_code, long_url, created_at)
        link.deactivate(deactivated_at)

        with pytest.raises(LinkAlreadyInactiveError, match=short_code.value):
            link.deactivate(deactivated_at + timedelta(seconds=1))
