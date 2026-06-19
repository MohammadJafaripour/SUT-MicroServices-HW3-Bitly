"""Unit tests for :class:`ReadRepository`.

Covers the operations the projector and the query-side handlers depend on:

* Schema bootstrap creates the ``link_view``, ``analytics``,
  ``processed_events``, and ``failed_events`` tables (Requirement 7.4).
* ``upsert_link_view`` round-trips through ``find_link_view``, and
  ``find_analytics`` reports zero clicks for a freshly seeded link
  (Requirements 4.1, 5.4).
* ``increment_click`` is idempotent on a duplicate ``event_id``
  (Requirements 4.4, 4.8, 9.6).
* ``last_clicked_at`` advances on a strictly newer ``occurred_at`` and
  stays put on an older one, while the click count still increments
  (Requirements 4.2, 4.6).
* A click event for an unknown short_code is discarded as a no-op while
  the ``event_id`` is still recorded so future redeliveries are also
  no-ops (Requirement 4.4).
* The 1-second read budget on ``find_link_view`` / ``find_analytics``
  surfaces as :class:`ReadDbUnavailableError` (Requirements 3.8, 5.6).

Validates: Requirements 3.8, 4.1, 4.2, 4.4, 4.6, 4.8, 5.4, 5.6, 7.4, 9.6
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from url_shortener.domain.value_objects import LinkStatus
from url_shortener.infrastructure import read_repository as read_repository_module
from url_shortener.infrastructure.read_repository import (
    AnalyticsView,
    LinkView,
    ReadDbUnavailableError,
    ReadRepository,
)


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    """Build a fixed UTC instant for deterministic timestamps in tests."""
    return datetime(year, month, day, hour, minute, 0, tzinfo=timezone.utc)


@pytest.fixture
async def repo(tmp_path: Path):
    """Open a fresh ``ReadRepository`` against a per-test SQLite file."""
    repository = await ReadRepository.open(tmp_path / "read.db")
    try:
        yield repository
    finally:
        await repository.close()


async def _seed_link(
    repo: ReadRepository,
    *,
    code: str = "abc1234",
    long_url: str = "https://example.com/path",
    status: LinkStatus = LinkStatus.ACTIVE,
    created_at: datetime | None = None,
) -> None:
    """Insert a ``link_view`` row with a zero-click analytics row."""
    if created_at is None:
        created_at = _utc(2025, 1, 15, 12, 0)
    await repo.upsert_link_view(code, long_url, status, created_at)


# ---------------------------------------------------------------------------
# Schema bootstrap (Req 7.4)
# ---------------------------------------------------------------------------


class TestSchemaBootstrap:
    async def test_open_creates_all_read_db_tables(self, tmp_path: Path) -> None:
        repository = await ReadRepository.open(tmp_path / "read.db")
        try:
            conn = repository._require_conn()
            async with conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ) as cursor:
                rows = await cursor.fetchall()
        finally:
            await repository.close()

        names = {row[0] for row in rows}
        # All four projector-managed tables must exist after bootstrap.
        assert {
            "link_view",
            "analytics",
            "processed_events",
            "failed_events",
        }.issubset(names)


# ---------------------------------------------------------------------------
# link_view + analytics round-trip (Req 4.1, 5.4)
# ---------------------------------------------------------------------------


class TestLinkViewAndAnalytics:
    async def test_upsert_creates_link_view_and_seeds_zero_click_row(
        self, repo: ReadRepository
    ) -> None:
        created = _utc(2025, 4, 1, 9, 0)
        await _seed_link(
            repo,
            code="seed1234",
            long_url="https://example.com/seed",
            created_at=created,
        )

        view = await repo.find_link_view("seed1234")
        analytics = await repo.find_analytics("seed1234")

        assert view == LinkView(
            short_code="seed1234",
            long_url="https://example.com/seed",
            status=LinkStatus.ACTIVE,
            created_at=created,
        )
        # Req 5.4: missing analytics rows project as click_count=0.
        assert analytics == AnalyticsView(
            short_code="seed1234",
            long_url="https://example.com/seed",
            status=LinkStatus.ACTIVE,
            click_count=0,
            last_clicked_at=None,
        )

    async def test_find_link_view_returns_none_for_unknown_code(
        self, repo: ReadRepository
    ) -> None:
        assert await repo.find_link_view("missing1") is None

    async def test_find_analytics_returns_none_for_unknown_code(
        self, repo: ReadRepository
    ) -> None:
        assert await repo.find_analytics("missing1") is None

    async def test_set_link_view_status_flips_status(
        self, repo: ReadRepository
    ) -> None:
        await _seed_link(repo, code="flipme01")

        await repo.set_link_view_status("flipme01", LinkStatus.INACTIVE)

        view = await repo.find_link_view("flipme01")
        assert view is not None
        assert view.status is LinkStatus.INACTIVE


# ---------------------------------------------------------------------------
# increment_click idempotency and ordering (Req 4.2, 4.4, 4.8, 9.6)
# ---------------------------------------------------------------------------


class TestIncrementClick:
    async def test_first_click_sets_count_to_one_and_last_clicked_at(
        self, repo: ReadRepository
    ) -> None:
        await _seed_link(repo, code="clicked1")
        occurred = _utc(2025, 5, 1, 10, 0)

        applied = await repo.increment_click("clicked1", occurred, uuid4())

        assert applied is True
        analytics = await repo.find_analytics("clicked1")
        assert analytics is not None
        assert analytics.click_count == 1
        assert analytics.last_clicked_at == occurred

    async def test_duplicate_event_id_is_noop_and_returns_false(
        self, repo: ReadRepository
    ) -> None:
        # Req 4.8 / 9.6: replaying the same event_id MUST NOT mutate state.
        await _seed_link(repo, code="dupe1234")
        occurred = _utc(2025, 5, 1, 10, 0)
        event_id = uuid4()

        first = await repo.increment_click("dupe1234", occurred, event_id)
        replay = await repo.increment_click("dupe1234", occurred, event_id)

        assert first is True
        assert replay is False

        analytics = await repo.find_analytics("dupe1234")
        assert analytics is not None
        assert analytics.click_count == 1
        assert analytics.last_clicked_at == occurred

    async def test_newer_occurred_at_advances_last_clicked_at(
        self, repo: ReadRepository
    ) -> None:
        # Req 4.2: ``last_clicked_at = MAX(stored, occurred_at)``.
        await _seed_link(repo, code="newerts1")
        first_at = _utc(2025, 5, 1, 10, 0)
        second_at = first_at + timedelta(hours=1)

        await repo.increment_click("newerts1", first_at, uuid4())
        await repo.increment_click("newerts1", second_at, uuid4())

        analytics = await repo.find_analytics("newerts1")
        assert analytics is not None
        assert analytics.click_count == 2
        assert analytics.last_clicked_at == second_at

    async def test_older_occurred_at_increments_count_but_keeps_timestamp(
        self, repo: ReadRepository
    ) -> None:
        # Req 4.6: out-of-order events must still count, but
        # ``last_clicked_at`` cannot regress.
        await _seed_link(repo, code="olderts1")
        newer = _utc(2025, 5, 1, 12, 0)
        older = newer - timedelta(hours=2)

        await repo.increment_click("olderts1", newer, uuid4())
        await repo.increment_click("olderts1", older, uuid4())

        analytics = await repo.find_analytics("olderts1")
        assert analytics is not None
        assert analytics.click_count == 2
        assert analytics.last_clicked_at == newer

    async def test_missing_link_is_discarded_but_event_id_recorded(
        self, repo: ReadRepository
    ) -> None:
        # Req 4.4: an event for an unknown short_code is a no-op, but the
        # event_id must be persisted so a redelivery is also a no-op.
        occurred = _utc(2025, 5, 1, 10, 0)
        event_id = uuid4()

        first = await repo.increment_click("ghost123", occurred, event_id)
        replay = await repo.increment_click("ghost123", occurred, event_id)

        assert first is False
        assert replay is False

        # No link_view, no analytics row created.
        assert await repo.find_link_view("ghost123") is None
        assert await repo.find_analytics("ghost123") is None

        # The event_id is recorded in ``processed_events`` so we know the
        # second call short-circuited via dedupe rather than the missing-
        # link branch.
        conn = repo._require_conn()
        async with conn.execute(
            "SELECT COUNT(*) FROM processed_events WHERE event_id = ?",
            (str(event_id),),
        ) as cursor:
            row = await cursor.fetchone()
        assert row is not None and row[0] == 1


# ---------------------------------------------------------------------------
# 1-second read timeout (Req 3.8, 5.6)
# ---------------------------------------------------------------------------


class TestReadTimeout:
    async def test_find_link_view_translates_timeout_into_unavailable_error(
        self, repo: ReadRepository, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Force the read budget to 0 so any awaitable that yields control
        # at all blows past the deadline. ``asyncio.wait_for(..., 0)``
        # raises TimeoutError, which the repository must translate to
        # ReadDbUnavailableError per the design.
        monkeypatch.setattr(
            read_repository_module, "READ_TIMEOUT_SECONDS", 0.0, raising=True
        )

        await _seed_link(repo, code="timeout1")

        with pytest.raises(ReadDbUnavailableError):
            await repo.find_link_view("timeout1")

    async def test_find_analytics_translates_timeout_into_unavailable_error(
        self, repo: ReadRepository, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            read_repository_module, "READ_TIMEOUT_SECONDS", 0.0, raising=True
        )

        await _seed_link(repo, code="timeout2")

        with pytest.raises(ReadDbUnavailableError):
            await repo.find_analytics("timeout2")

    async def test_default_read_timeout_is_one_second(self) -> None:
        # The interface layer maps ReadDbUnavailableError to HTTP 503; the
        # 1-second budget is the contract callers depend on.
        assert read_repository_module.READ_TIMEOUT_SECONDS == 1.0
