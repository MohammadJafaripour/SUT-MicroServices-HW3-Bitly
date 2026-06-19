"""Unit tests for :class:`WriteRepository`.

Covers the operations the command-side handlers depend on:

* Schema bootstrap creates the ``links`` table with the expected columns
  (Requirements 6.3, 7.4).
* :meth:`insert_link` round-trips through :meth:`find_by_code` for a
  freshly created aggregate (Requirements 1.1, 2.1).
* A second insert of the same ``short_code`` raises
  :class:`ShortCodeCollisionError` so :class:`CreateLinkHandler` can iterate
  fresh codes (Requirement 1.3).
* :meth:`update_status` flips the lifecycle fields without disturbing the
  identity-bearing fields (Requirements 2.1, 2.7).
* :meth:`find_by_code` returns ``None`` for an unknown code so the
  application layer can map it to HTTP 404.

Validates: Requirements 1.1, 1.3, 2.1, 2.7, 6.3, 7.4
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from url_shortener.domain.link import Link
from url_shortener.domain.value_objects import LinkStatus, LongURL, ShortCode
from url_shortener.infrastructure.write_repository import (
    ShortCodeCollisionError,
    WriteRepository,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_link(
    *,
    short_code: str = "abc1234",
    long_url: str = "https://example.com/path",
    status: LinkStatus = LinkStatus.ACTIVE,
    created_at: datetime | None = None,
    deactivated_at: datetime | None = None,
) -> Link:
    """Construct a Link aggregate without going through ``Link.create``.

    The repository is meant to round-trip whatever values the aggregate
    holds, so direct construction keeps these tests focused on persistence
    rather than aggregate factory behaviour.
    """
    if created_at is None:
        created_at = datetime(2025, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
    return Link(
        short_code=ShortCode(short_code),
        long_url=LongURL(long_url),
        status=status,
        created_at=created_at,
        deactivated_at=deactivated_at,
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
async def repo(tmp_path: Path):
    """Open a fresh ``WriteRepository`` against a per-test SQLite file.

    Using ``tmp_path`` keeps each test isolated from every other test, and
    closing the repository in the teardown half of the fixture flushes the
    WAL file so PyTest's tmp-directory cleanup does not race with SQLite.
    """
    repository = await WriteRepository.open(tmp_path / "write.db")
    try:
        yield repository
    finally:
        await repository.close()


# ---------------------------------------------------------------------------
# Schema bootstrap (Req 6.3, 7.4)
# ---------------------------------------------------------------------------


class TestSchemaBootstrap:
    async def test_open_creates_links_table_with_expected_columns(
        self, tmp_path: Path
    ) -> None:
        repository = await WriteRepository.open(tmp_path / "write.db")
        try:
            conn = repository._require_conn()
            async with conn.execute("PRAGMA table_info(links)") as cursor:
                rows = await cursor.fetchall()
        finally:
            await repository.close()

        column_names = {row[1] for row in rows}
        assert column_names == {
            "short_code",
            "long_url",
            "status",
            "created_at",
            "deactivated_at",
        }

    async def test_ensure_schema_is_idempotent(self, tmp_path: Path) -> None:
        # Calling ensure_schema after open must not raise; it's used by the
        # startup helper as an explicit fail-fast check (Req 7.4).
        repository = await WriteRepository.open(tmp_path / "write.db")
        try:
            await repository.ensure_schema()
            await repository.ensure_schema()
        finally:
            await repository.close()


# ---------------------------------------------------------------------------
# insert + find round-trip (Req 1.1, 2.1)
# ---------------------------------------------------------------------------


class TestInsertAndFind:
    async def test_insert_and_find_returns_aggregate_with_same_fields(
        self, repo: WriteRepository
    ) -> None:
        created_at = datetime(2025, 6, 1, 9, 30, 0, tzinfo=timezone.utc)
        link = _make_link(
            short_code="Abc1234",
            long_url="https://example.com/foo",
            created_at=created_at,
        )

        await repo.insert_link(link)
        loaded = await repo.find_by_code(ShortCode("Abc1234"))

        assert loaded is not None
        assert loaded.short_code == ShortCode("Abc1234")
        assert loaded.long_url == LongURL("https://example.com/foo")
        assert loaded.status is LinkStatus.ACTIVE
        assert loaded.created_at == created_at
        assert loaded.deactivated_at is None

    async def test_find_by_code_accepts_plain_string(
        self, repo: WriteRepository
    ) -> None:
        # The helpers coerce ``ShortCode`` and ``str``; both must work.
        link = _make_link(short_code="lookupX")
        await repo.insert_link(link)
        loaded = await repo.find_by_code("lookupX")
        assert loaded is not None
        assert loaded.short_code == ShortCode("lookupX")

    async def test_find_by_code_returns_none_for_unknown_code(
        self, repo: WriteRepository
    ) -> None:
        # ``None`` is what the application layer keys off to return 404.
        loaded = await repo.find_by_code(ShortCode("missing1"))
        assert loaded is None


# ---------------------------------------------------------------------------
# UNIQUE collision (Req 1.3)
# ---------------------------------------------------------------------------


class TestUniqueCollision:
    async def test_duplicate_short_code_raises_collision_error(
        self, repo: WriteRepository
    ) -> None:
        # Different long_url to demonstrate the constraint applies to the
        # primary key alone, not the row's payload.
        first = _make_link(short_code="dupe123", long_url="https://example.com/a")
        second = _make_link(short_code="dupe123", long_url="https://example.com/b")

        await repo.insert_link(first)
        with pytest.raises(ShortCodeCollisionError) as exc_info:
            await repo.insert_link(second)

        assert exc_info.value.short_code == "dupe123"

    async def test_collision_does_not_overwrite_existing_row(
        self, repo: WriteRepository
    ) -> None:
        # The retry loop in CreateLinkHandler depends on the original row
        # remaining intact when a duplicate insert is rejected.
        original_created = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        first = _make_link(
            short_code="keepit7",
            long_url="https://example.com/original",
            created_at=original_created,
        )
        await repo.insert_link(first)

        clobber = _make_link(
            short_code="keepit7",
            long_url="https://example.com/clobber",
            created_at=original_created + timedelta(days=1),
        )
        with pytest.raises(ShortCodeCollisionError):
            await repo.insert_link(clobber)

        loaded = await repo.find_by_code(ShortCode("keepit7"))
        assert loaded is not None
        assert loaded.long_url == LongURL("https://example.com/original")
        assert loaded.created_at == original_created


# ---------------------------------------------------------------------------
# update_status (Req 2.1, 2.7)
# ---------------------------------------------------------------------------


class TestUpdateStatus:
    async def test_update_status_records_inactive_and_timestamp(
        self, repo: WriteRepository
    ) -> None:
        created = datetime(2025, 2, 10, 8, 0, 0, tzinfo=timezone.utc)
        deactivated = created + timedelta(hours=2)
        link = _make_link(short_code="statusX", created_at=created)
        await repo.insert_link(link)

        await repo.update_status(
            ShortCode("statusX"), LinkStatus.INACTIVE, deactivated
        )

        loaded = await repo.find_by_code(ShortCode("statusX"))
        assert loaded is not None
        assert loaded.status is LinkStatus.INACTIVE
        assert loaded.deactivated_at == deactivated

    async def test_update_status_preserves_identity_fields(
        self, repo: WriteRepository
    ) -> None:
        # Req 2.7: short_code, long_url, and created_at must survive a
        # status flip unchanged.
        created = datetime(2025, 3, 1, 0, 0, 0, tzinfo=timezone.utc)
        link = _make_link(
            short_code="keepid7",
            long_url="https://example.com/keep",
            created_at=created,
        )
        await repo.insert_link(link)

        await repo.update_status(
            ShortCode("keepid7"),
            LinkStatus.INACTIVE,
            created + timedelta(minutes=5),
        )

        loaded = await repo.find_by_code(ShortCode("keepid7"))
        assert loaded is not None
        assert loaded.short_code == ShortCode("keepid7")
        assert loaded.long_url == LongURL("https://example.com/keep")
        assert loaded.created_at == created

    async def test_update_status_for_missing_row_is_noop(
        self, repo: WriteRepository
    ) -> None:
        # The handler is expected to detect the missing row beforehand;
        # the repository itself silently does nothing.
        await repo.update_status(
            ShortCode("nothere"),
            LinkStatus.INACTIVE,
            datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc),
        )
        loaded = await repo.find_by_code(ShortCode("nothere"))
        assert loaded is None
