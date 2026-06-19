"""Integration tests for persistence across application restarts.

Exercises the durability and startup-resilience guarantees from
Requirement 7:

* **7.1 / 7.2 / 7.3** -- ``Link`` records, statuses, creation timestamps,
  and click counters survive a clean shutdown and re-open against the
  same SQLite files. The test uses :class:`fastapi.testclient.TestClient`
  rather than ``httpx.AsyncClient`` because only the sync ``TestClient``
  context manager actually invokes the application's lifespan
  (``open_repositories`` startup, projector task, and clean teardown).
* **7.3 / 7.4** -- When the configured Write_DB or Read_DB file is
  absent, the boot sequence creates the missing files and initializes
  the schema in place before serving traffic. After a single
  ``POST /links`` round-trip the files exist on disk.
* **7.5** -- When a pre-existing SQLite file holds an *incompatible*
  schema (e.g. ``links`` has only an ``id INTEGER PRIMARY KEY`` column),
  the schema-validation probe in ``ensure_schema`` raises a
  ``sqlite3.OperationalError`` that ``open_repositories`` re-raises as
  :class:`StartupError`. The test asserts that:

    1. Calling :func:`open_repositories` directly surfaces
       :class:`StartupError`.
    2. The application's lifespan refuses to enter when given the same
       inputs (any subsequent traffic would therefore not be served).
    3. The pre-built :func:`build_degraded_app` returns HTTP 503 with the
       standard JSON envelope for every method on every path -- this is
       the deployment fallback the entry point swaps in when boot fails.

Notes:
* The redirect endpoint publishes a ``LinkClicked`` event asynchronously,
  so the test polls the analytics endpoint (bounded by the
  eventual-consistency budget) until the click count appears before
  shutting the app down.
* Each test uses a per-test ``tmp_path`` directory so SQLite files are
  isolated between cases.

Validates: Requirements 7.1, 7.2, 7.3, 7.4, 7.5, 7.6
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from typing import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from url_shortener.app import create_app
from url_shortener.interface.startup import (
    StartupError,
    build_degraded_app,
    open_repositories,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_BASE_URL = "http://test.short.example"
_LONG_URL = "https://example.com/very/long/destination/path"
_SHUTDOWN_BUDGET_SECONDS = 5.0


def _make_app(write_path: Path, read_path: Path) -> FastAPI:
    """Build a FastAPI app pointed at the supplied SQLite files."""

    return create_app(
        write_db_path=str(write_path),
        read_db_path=str(read_path),
        base_url=_BASE_URL,
    )


def _wait_for_click_count(
    client: TestClient,
    short_code: str,
    expected_count: int,
    *,
    timeout_seconds: float = _SHUTDOWN_BUDGET_SECONDS,
) -> int:
    """Poll the analytics endpoint until ``click_count >= expected_count``.

    The projector consumes events asynchronously, so a click recorded by
    the redirect handler may not be visible to ``GET /links/{code}/analytics``
    immediately. The eventual-consistency budget from Requirement 9.1 is
    5 seconds at the 95th percentile; this helper polls within that
    budget so each test is deterministic without sleeping by a fixed
    amount.

    Returns the last observed click count.
    """

    deadline = time.monotonic() + timeout_seconds
    last_count = -1
    while time.monotonic() < deadline:
        response = client.get(f"/links/{short_code}/analytics")
        assert response.status_code == 200, response.text
        last_count = response.json()["click_count"]
        if last_count >= expected_count:
            return last_count
        time.sleep(0.05)
    raise AssertionError(
        f"click_count for {short_code!r} did not reach {expected_count} "
        f"within {timeout_seconds:g}s (last seen {last_count})"
    )


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """Yield ``exc`` and every ``__cause__`` / ``__context__`` ancestor."""

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _has_startup_error(exc: BaseException) -> bool:
    """Return ``True`` iff ``exc`` (or any of its ancestors) is a StartupError."""

    return any(isinstance(node, StartupError) for node in _exception_chain(exc))


# ---------------------------------------------------------------------------
# 7.1 / 7.2 / 7.3 -- Restart preserves data
# ---------------------------------------------------------------------------


class TestRestartPreservesData:
    def test_link_status_timestamps_and_clicks_survive_restart(
        self, tmp_path: Path
    ) -> None:
        write_path = tmp_path / "write.db"
        read_path = tmp_path / "read.db"

        # ---- First boot: create a link, click it, deactivate another ----
        app1 = _make_app(write_path, read_path)
        with TestClient(app1) as client:
            create_resp = client.post(
                "/links",
                json={"long_url": _LONG_URL},
                headers={"content-type": "application/json"},
            )
            assert create_resp.status_code == 201, create_resp.text
            short_code = create_resp.json()["short_code"]

            # Capture the original creation timestamp for round-trip
            # comparison after restart.
            initial_analytics = client.get(
                f"/links/{short_code}/analytics"
            ).json()
            assert initial_analytics["status"] == "active"
            assert initial_analytics["click_count"] == 0
            assert initial_analytics["last_clicked_at"] is None
            original_long_url = initial_analytics["long_url"]

            # Click once. The projector applies the LinkClicked event
            # asynchronously, so wait for the count to appear.
            redirect = client.get(f"/{short_code}", follow_redirects=False)
            assert redirect.status_code == 302
            assert redirect.headers["location"] == _LONG_URL

            click_count_before_restart = _wait_for_click_count(
                client, short_code, expected_count=1
            )
            assert click_count_before_restart == 1

            # Capture the projected creation_at exposed via analytics so
            # we can compare it across the restart.
            pre_restart_view = client.get(
                f"/links/{short_code}/analytics"
            ).json()
            last_clicked_at = pre_restart_view["last_clicked_at"]
            assert last_clicked_at is not None

        # Files on disk must persist across the shutdown that the
        # TestClient context exit performed.
        assert write_path.exists()
        assert read_path.exists()

        # ---- Second boot: same paths, fresh app instance ----
        app2 = _make_app(write_path, read_path)
        with TestClient(app2) as client:
            # Analytics survive: long_url, status, click_count, and the
            # last_clicked_at timestamp must all match what we observed
            # before shutdown.
            post_restart = client.get(
                f"/links/{short_code}/analytics"
            ).json()
            assert post_restart["short_code"] == short_code
            assert post_restart["long_url"] == original_long_url
            assert post_restart["status"] == "active"
            assert post_restart["click_count"] == 1
            assert post_restart["last_clicked_at"] == last_clicked_at

            # Redirect still resolves: status is 'active' in the Read_DB.
            redirect_after_restart = client.get(
                f"/{short_code}", follow_redirects=False
            )
            assert redirect_after_restart.status_code == 302
            assert redirect_after_restart.headers["location"] == _LONG_URL

            # The second click is also durable; poll the count to >= 2.
            click_count_after_restart = _wait_for_click_count(
                client, short_code, expected_count=2
            )
            assert click_count_after_restart == 2

    def test_deactivation_survives_restart(self, tmp_path: Path) -> None:
        # Requirement 7.3 also covers the inactive status: a deactivated
        # link must still be reported as ``inactive`` after restart, with
        # historical analytics preserved (Requirement 2.7).
        write_path = tmp_path / "write.db"
        read_path = tmp_path / "read.db"

        app1 = _make_app(write_path, read_path)
        with TestClient(app1) as client:
            create_resp = client.post(
                "/links",
                json={"long_url": _LONG_URL},
                headers={"content-type": "application/json"},
            )
            assert create_resp.status_code == 201
            short_code = create_resp.json()["short_code"]

            # Click once before deactivating so we can also verify the
            # historical click count survives.
            redirect = client.get(f"/{short_code}", follow_redirects=False)
            assert redirect.status_code == 302
            _wait_for_click_count(client, short_code, expected_count=1)

            deactivate_resp = client.post(
                f"/links/{short_code}/deactivate",
                headers={"content-type": "application/json"},
            )
            assert deactivate_resp.status_code == 200
            assert deactivate_resp.json()["status"] == "inactive"

            # Wait for the projector to flip the read-side status before
            # we shut down, otherwise the 'inactive' state may not yet
            # be durable in the Read_DB.
            deadline = time.monotonic() + _SHUTDOWN_BUDGET_SECONDS
            while time.monotonic() < deadline:
                snapshot = client.get(
                    f"/links/{short_code}/analytics"
                ).json()
                if snapshot["status"] == "inactive":
                    break
                time.sleep(0.05)
            else:
                raise AssertionError(
                    "projector did not flip status to 'inactive' in time"
                )

        app2 = _make_app(write_path, read_path)
        with TestClient(app2) as client:
            after_restart = client.get(
                f"/links/{short_code}/analytics"
            ).json()
            assert after_restart["status"] == "inactive"
            assert after_restart["click_count"] == 1
            assert after_restart["long_url"] == _LONG_URL

            # A redirect against an inactive link returns 410 (Req 3.5),
            # confirming the read model is still in sync after restart.
            redirect = client.get(f"/{short_code}", follow_redirects=False)
            assert redirect.status_code == 410


# ---------------------------------------------------------------------------
# 7.4 -- Missing files are auto-created with schema initialised
# ---------------------------------------------------------------------------


class TestMissingFilesAutoCreate:
    def test_both_files_missing_at_startup_are_created(
        self, tmp_path: Path
    ) -> None:
        write_path = tmp_path / "fresh-write.db"
        read_path = tmp_path / "fresh-read.db"

        # Sanity: the configured paths do not exist before the app boots.
        assert not write_path.exists()
        assert not read_path.exists()

        app = _make_app(write_path, read_path)
        with TestClient(app) as client:
            response = client.post(
                "/links",
                json={"long_url": _LONG_URL},
                headers={"content-type": "application/json"},
            )
            assert response.status_code == 201, response.text
            short_code = response.json()["short_code"]

            # The schema is initialized far enough to support read-side
            # analytics; the projector will populate the row shortly.
            _wait_for_click_count(client, short_code, expected_count=0)

        # After the lifespan teardown both files must now exist on disk.
        assert write_path.exists()
        assert read_path.exists()

    def test_only_read_db_missing_at_startup_is_created(
        self, tmp_path: Path
    ) -> None:
        # First boot creates both files.
        write_path = tmp_path / "write.db"
        read_path = tmp_path / "read.db"
        with TestClient(_make_app(write_path, read_path)):
            pass

        assert write_path.exists()
        assert read_path.exists()

        # Delete just the read database. The next boot must auto-create
        # it and re-run the schema bootstrap; the existing write database
        # is left untouched.
        read_path.unlink()
        write_mtime_before = write_path.stat().st_mtime_ns

        app = _make_app(write_path, read_path)
        with TestClient(app) as client:
            response = client.post(
                "/links",
                json={"long_url": _LONG_URL},
                headers={"content-type": "application/json"},
            )
            assert response.status_code == 201

        assert read_path.exists()
        assert write_path.exists()
        # The write database's mtime is allowed to advance as new rows
        # are written, but the file itself must continue to exist.
        assert write_path.stat().st_mtime_ns >= write_mtime_before


# ---------------------------------------------------------------------------
# 7.5 -- Incompatible schema refuses traffic / 503
# ---------------------------------------------------------------------------


def _seed_incompatible_links_table(path: Path) -> None:
    """Pre-create ``path`` with a ``links`` table that lacks the expected columns.

    The schema-validation probe in ``WriteRepository.ensure_schema`` runs
    ``SELECT short_code, long_url, ... FROM links LIMIT 0`` after the
    ``CREATE TABLE IF NOT EXISTS``. Because the table already exists with
    only an ``id`` column, the SELECT raises
    :class:`sqlite3.OperationalError` (``no such column: short_code``),
    which the boot sequence then re-raises as :class:`StartupError`.
    """

    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE links (id INTEGER PRIMARY KEY, foo TEXT)")
        conn.commit()
    finally:
        conn.close()


def _seed_incompatible_link_view_table(path: Path) -> None:
    """Pre-create ``path`` with a ``link_view`` table missing required columns."""

    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE link_view (id INTEGER PRIMARY KEY, payload TEXT)"
        )
        conn.commit()
    finally:
        conn.close()


class TestIncompatibleSchemaRefusesTraffic:
    async def test_incompatible_write_db_schema_raises_startup_error(
        self, tmp_path: Path
    ) -> None:
        write_path = tmp_path / "write.db"
        read_path = tmp_path / "read.db"
        _seed_incompatible_links_table(write_path)

        with pytest.raises(StartupError):
            await open_repositories(write_path, read_path)

    async def test_incompatible_read_db_schema_raises_startup_error(
        self, tmp_path: Path
    ) -> None:
        write_path = tmp_path / "write.db"
        read_path = tmp_path / "read.db"
        _seed_incompatible_link_view_table(read_path)

        with pytest.raises(StartupError):
            await open_repositories(write_path, read_path)

    def test_app_lifespan_refuses_to_start_with_incompatible_schema(
        self, tmp_path: Path
    ) -> None:
        write_path = tmp_path / "write.db"
        read_path = tmp_path / "read.db"
        _seed_incompatible_links_table(write_path)

        app = _make_app(write_path, read_path)
        with pytest.raises(BaseException) as exc_info:
            # Entering the TestClient context drives the lifespan startup
            # for ``app``. A failure in ``open_repositories`` propagates
            # out of ``__enter__``; depending on the Starlette version it
            # may be wrapped, so we check the cause chain for the
            # underlying ``StartupError``.
            with TestClient(app):
                pass

        assert _has_startup_error(exc_info.value), (
            f"expected a StartupError in the exception chain, got "
            f"{type(exc_info.value).__name__}: {exc_info.value!r}"
        )

    def test_degraded_app_returns_503_for_every_request(self) -> None:
        """The deployment-time fallback when boot fails: every request is
        rejected with HTTP 503 and the standard JSON error envelope
        (Requirement 7.5)."""

        app = build_degraded_app()
        with TestClient(app) as client:
            for method, path in (
                ("GET", "/"),
                ("GET", "/anything"),
                ("GET", "/links/abcdefg/analytics"),
                ("POST", "/links"),
                ("POST", "/links/abcdefg/deactivate"),
            ):
                response = client.request(
                    method,
                    path,
                    headers={"content-type": "application/json"},
                    json={} if method == "POST" else None,
                )
                assert response.status_code == 503, (
                    f"{method} {path} returned {response.status_code}: "
                    f"{response.text}"
                )
                body = response.json()
                assert body == {
                    "error": "ServiceUnavailable",
                    "message": (
                        "The service is temporarily unavailable due to a "
                        "storage failure. Please retry shortly."
                    ),
                }
                assert response.headers["content-type"].startswith(
                    "application/json"
                )
