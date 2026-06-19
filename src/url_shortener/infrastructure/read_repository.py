"""Async SQLite-backed Read_DB repository for the URL Shortener.

The :class:`ReadRepository` owns a single ``aiosqlite`` connection to
``read.db`` and provides the operations that the :class:`Projector` and the
query-side handlers (:mod:`resolve_short_code`, :mod:`get_analytics`) need.

Design constraints implemented here:

* The connection is opened in WAL journal mode with ``PRAGMA synchronous=FULL``
  so that projector commits are durable across process termination
  (Requirements 6.2, 6.3, 7.2, 7.4).
* Read methods (:meth:`find_link_view`, :meth:`find_analytics`) are bounded by
  a 1-second timeout. Exceeding the bound, or any underlying SQLite operational
  error during a read, raises :class:`ReadDbUnavailableError`, which the
  interface layer maps to HTTP 503 (Requirements 3.8, 5.6).
* :meth:`increment_click` runs the idempotent click-projection transaction
  described in the design's *Projector* section. It dedupes on
  ``processed_events`` (Requirements 4.8, 9.6), discards events whose
  ``link_view`` row is missing while still recording the ``event_id`` so future
  redeliveries are also no-ops (Requirement 4.4), and on success increments
  the click counter and advances ``last_clicked_at`` only when the event's
  timestamp is newer (Requirements 4.1, 4.2, 4.6).
* :meth:`record_failed_event` persists terminally failed projections for the
  operator-retrievable diagnostic surface (Requirements 4.7, 9.4, 9.5).

References:
    Requirements: 3.1, 3.4, 3.5, 3.8, 4.1, 4.2, 4.4, 4.6, 4.8, 5.1, 5.4, 5.6,
                  6.2, 6.3, 7.2, 7.4, 9.6
    Design: "Read_DB" schema, "ReadRepository", and "Projector" sections
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, TypeVar
from uuid import UUID

import aiosqlite

from url_shortener.domain.value_objects import LinkStatus

__all__ = [
    "ReadDbUnavailableError",
    "LinkView",
    "AnalyticsView",
    "ReadRepository",
    "READ_TIMEOUT_SECONDS",
]


# ---------------------------------------------------------------------------
# Public types and errors
# ---------------------------------------------------------------------------

READ_TIMEOUT_SECONDS: float = 1.0
"""Per-read statement budget. SQLite has no native per-statement timeout, so
read methods wrap their queries in :func:`asyncio.wait_for`. Exceeding this
budget surfaces as :class:`ReadDbUnavailableError` (HTTP 503 at the edge)."""


class ReadDbUnavailableError(RuntimeError):
    """The Read_DB is unreachable or a read query exceeded the 1-second budget.

    The interface layer maps this to HTTP 503 (Requirements 3.8, 5.6).
    """


@dataclass(frozen=True, slots=True)
class LinkView:
    """A single ``link_view`` row, used by the redirect path."""

    short_code: str
    long_url: str
    status: LinkStatus
    created_at: datetime


@dataclass(frozen=True, slots=True)
class AnalyticsView:
    """A ``link_view`` row joined with its ``analytics`` row (if any).

    When no clicks have been projected for a link, ``click_count`` is ``0`` and
    ``last_clicked_at`` is ``None`` (Requirement 5.4).
    """

    short_code: str
    long_url: str
    status: LinkStatus
    click_count: int
    last_clicked_at: datetime | None


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_LINK_VIEW_DDL = """
CREATE TABLE IF NOT EXISTS link_view (
    short_code  TEXT PRIMARY KEY,
    long_url    TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('active', 'inactive')),
    created_at  TEXT NOT NULL
)
"""

_ANALYTICS_DDL = """
CREATE TABLE IF NOT EXISTS analytics (
    short_code        TEXT PRIMARY KEY REFERENCES link_view(short_code),
    click_count       INTEGER NOT NULL DEFAULT 0 CHECK (click_count >= 0),
    last_clicked_at   TEXT
)
"""

_PROCESSED_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS processed_events (
    event_id     TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL
)
"""

_FAILED_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS failed_events (
    event_id     TEXT PRIMARY KEY,
    short_code   TEXT NOT NULL,
    occurred_at  TEXT NOT NULL,
    failed_at    TEXT NOT NULL,
    reason       TEXT NOT NULL
)
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_T = TypeVar("_T")


def _to_iso(dt: datetime) -> str:
    """Render a ``datetime`` as a UTC, fixed-width ISO-8601 string.

    The format used here always emits microsecond precision and a ``Z`` suffix
    so that string comparison (used by ``MAX(...)`` in :meth:`increment_click`
    via ``COALESCE``) coincides with chronological ordering.
    """

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _from_iso(value: str | None) -> datetime | None:
    """Parse an ISO-8601 string previously written by :func:`_to_iso`.

    Tolerates both ``Z``-suffixed and ``+00:00``-suffixed timestamps so that
    rows written by other tooling are still readable.
    """

    if value is None:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value)


def _coerce_short_code(code: Any) -> str:
    """Accept either a ``ShortCode`` value object or a plain ``str``."""

    return str(code)


def _coerce_status(status: Any) -> str:
    if isinstance(status, LinkStatus):
        return status.value
    return str(status)


def _coerce_event_id(event_id: Any) -> str:
    if isinstance(event_id, UUID):
        return str(event_id)
    return str(event_id)


# ---------------------------------------------------------------------------
# Repository
# ---------------------------------------------------------------------------


class ReadRepository:
    """Async repository over a single ``aiosqlite`` connection to ``read.db``.

    The connection is opened in autocommit mode (``isolation_level=None``) so
    that BEGIN / COMMIT are issued explicitly by the methods that need atomic
    multi-statement transactions (:meth:`upsert_link_view`,
    :meth:`increment_click`). Single-statement methods rely on SQLite's
    statement-level autocommit.
    """

    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        self._conn: aiosqlite.Connection | None = None

    # -- lifecycle --------------------------------------------------------

    @classmethod
    async def open(cls, path: str | Path) -> "ReadRepository":
        """Construct, connect, and ensure the schema in one call."""

        repo = cls(path)
        await repo.connect()
        return repo

    async def connect(self) -> None:
        """Open the connection, apply PRAGMAs, and create the schema."""

        if self._conn is not None:
            return
        conn = await aiosqlite.connect(self._path, isolation_level=None)
        try:
            await conn.execute("PRAGMA journal_mode=WAL")
            await conn.execute("PRAGMA synchronous=FULL")
            await conn.execute("PRAGMA foreign_keys=ON")
            await self._ensure_schema(conn)
        except Exception:
            await conn.close()
            raise
        self._conn = conn

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def __aenter__(self) -> "ReadRepository":
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def ensure_schema(self) -> None:
        """Create the Read_DB tables if they do not yet exist.

        :meth:`connect` already calls this internally; the public method exists
        so that startup helpers and tests can invoke it explicitly.
        """

        conn = self._require_conn()
        await self._ensure_schema(conn)

    @staticmethod
    async def _ensure_schema(conn: aiosqlite.Connection) -> None:
        await conn.execute(_LINK_VIEW_DDL)
        await conn.execute(_ANALYTICS_DDL)
        await conn.execute(_PROCESSED_EVENTS_DDL)
        await conn.execute(_FAILED_EVENTS_DDL)
        # Validate that any pre-existing tables by these names actually
        # have the columns the application expects. ``CREATE TABLE IF
        # NOT EXISTS`` is a no-op when a table already exists, so a file
        # with a different schema would otherwise pass startup and only
        # fail at runtime. Probe each required column with a ``LIMIT 0``
        # query so a missing column raises immediately and the boot
        # sequence fails fast (Requirement 7.5).
        await conn.execute(
            "SELECT short_code, long_url, status, created_at "
            "FROM link_view LIMIT 0"
        )
        await conn.execute(
            "SELECT short_code, click_count, last_clicked_at "
            "FROM analytics LIMIT 0"
        )
        await conn.execute(
            "SELECT event_id, processed_at FROM processed_events LIMIT 0"
        )
        await conn.execute(
            "SELECT event_id, short_code, occurred_at, failed_at, reason "
            "FROM failed_events LIMIT 0"
        )

    # -- internals --------------------------------------------------------

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError(
                "ReadRepository is not connected; call connect() or use "
                "ReadRepository.open(...) before issuing queries."
            )
        return self._conn

    @staticmethod
    async def _with_read_timeout(awaitable: Awaitable[_T]) -> _T:
        """Bound a read-side coroutine by ``READ_TIMEOUT_SECONDS``.

        Translates timeouts and SQLite operational errors into
        :class:`ReadDbUnavailableError` so the interface layer can return 503
        without leaking implementation-specific exception types.
        """

        try:
            return await asyncio.wait_for(awaitable, timeout=READ_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            raise ReadDbUnavailableError(
                f"Read_DB query exceeded the {READ_TIMEOUT_SECONDS:g}-second timeout"
            ) from exc
        except sqlite3.OperationalError as exc:
            raise ReadDbUnavailableError(f"Read_DB unavailable: {exc}") from exc

    # -- read paths -------------------------------------------------------

    async def find_link_view(self, code: Any) -> LinkView | None:
        """Return the ``link_view`` row for ``code`` or ``None`` if absent.

        Bounded by the 1-second read budget (Requirement 3.8).
        """

        code_str = _coerce_short_code(code)

        async def _query() -> LinkView | None:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT short_code, long_url, status, created_at "
                "FROM link_view WHERE short_code = ?",
                (code_str,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            return LinkView(
                short_code=row[0],
                long_url=row[1],
                status=LinkStatus(row[2]),
                created_at=_from_iso(row[3]),  # type: ignore[arg-type]
            )

        return await self._with_read_timeout(_query())

    async def find_analytics(self, code: Any) -> AnalyticsView | None:
        """Return the analytics view for ``code``, or ``None`` if no
        ``link_view`` row exists.

        Missing analytics rows are projected as ``click_count=0`` and
        ``last_clicked_at=None`` so that callers do not have to special-case
        zero-click links (Requirement 5.4). Bounded by the 1-second read
        budget (Requirement 5.6).
        """

        code_str = _coerce_short_code(code)

        async def _query() -> AnalyticsView | None:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT lv.short_code, lv.long_url, lv.status, "
                "       COALESCE(a.click_count, 0), a.last_clicked_at "
                "FROM link_view AS lv "
                "LEFT JOIN analytics AS a ON a.short_code = lv.short_code "
                "WHERE lv.short_code = ?",
                (code_str,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            return AnalyticsView(
                short_code=row[0],
                long_url=row[1],
                status=LinkStatus(row[2]),
                click_count=int(row[3]),
                last_clicked_at=_from_iso(row[4]),
            )

        return await self._with_read_timeout(_query())

    # -- write paths (used by the projector) -----------------------------

    async def upsert_link_view(
        self,
        code: Any,
        long_url: str,
        status: Any,
        created_at: datetime,
    ) -> None:
        """Insert or update a ``link_view`` row and seed an empty analytics row.

        Used by the projector when handling a ``LinkCreated`` event. Ensuring
        the analytics row exists here (with ``INSERT OR IGNORE``) keeps the
        click projection's foreign-key invariant intact while preserving any
        already-recorded click counters when the projector replays older
        ``LinkCreated`` events (Requirements 4.1, 9.6).
        """

        conn = self._require_conn()
        code_str = _coerce_short_code(code)
        status_str = _coerce_status(status)
        created_str = _to_iso(created_at)
        await conn.execute("BEGIN IMMEDIATE")
        try:
            await conn.execute(
                "INSERT INTO link_view (short_code, long_url, status, created_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(short_code) DO UPDATE SET "
                "  long_url = excluded.long_url, "
                "  status = excluded.status, "
                "  created_at = excluded.created_at",
                (code_str, str(long_url), status_str, created_str),
            )
            await conn.execute(
                "INSERT OR IGNORE INTO analytics "
                "(short_code, click_count, last_clicked_at) "
                "VALUES (?, 0, NULL)",
                (code_str,),
            )
            await conn.execute("COMMIT")
        except Exception:
            await self._safe_rollback(conn)
            raise

    async def set_link_view_status(self, code: Any, status: Any) -> None:
        """Flip the ``status`` of an existing ``link_view`` row.

        Used by the projector when handling a ``LinkDeactivated`` event. When
        the row does not exist this is a no-op; the historical analytics row
        (if any) is preserved per Requirement 2.7.
        """

        conn = self._require_conn()
        await conn.execute(
            "UPDATE link_view SET status = ? WHERE short_code = ?",
            (_coerce_status(status), _coerce_short_code(code)),
        )

    async def increment_click(
        self,
        code: Any,
        occurred_at: datetime,
        event_id: Any,
    ) -> bool:
        """Apply a ``LinkClicked`` projection idempotently.

        Returns ``True`` when this call advanced the analytics row, ``False``
        when the event is a duplicate (already recorded in
        ``processed_events``) or the link is unknown to the read model. In
        both ``False`` cases the ``event_id`` is recorded as processed so that
        any subsequent redelivery is also a no-op (Requirements 4.4, 4.8,
        9.6).

        The whole operation runs inside a single ``BEGIN IMMEDIATE`` /
        ``COMMIT`` transaction so the dedupe check and the counter update are
        atomic with respect to other projector activity. ``last_clicked_at``
        advances only when ``occurred_at`` is strictly newer than the stored
        value, implemented as ``MAX(COALESCE(last_clicked_at, ''),
        excluded.last_clicked_at)`` over fixed-width ISO-8601 strings
        (Requirement 4.2).
        """

        conn = self._require_conn()
        code_str = _coerce_short_code(code)
        event_id_str = _coerce_event_id(event_id)
        occurred_str = _to_iso(occurred_at)
        processed_at = _to_iso(datetime.now(timezone.utc))

        await conn.execute("BEGIN IMMEDIATE")
        try:
            # 1. Idempotency: if we have already projected this event_id,
            #    leave the read model untouched.
            async with conn.execute(
                "SELECT 1 FROM processed_events WHERE event_id = ?",
                (event_id_str,),
            ) as cursor:
                if await cursor.fetchone() is not None:
                    await conn.execute("COMMIT")
                    return False

            # 2. If the link is unknown to the read model, discard the event
            #    but still record event_id so future redeliveries are also
            #    discarded.
            async with conn.execute(
                "SELECT 1 FROM link_view WHERE short_code = ?",
                (code_str,),
            ) as cursor:
                link_exists = await cursor.fetchone() is not None
            if not link_exists:
                await conn.execute(
                    "INSERT INTO processed_events (event_id, processed_at) "
                    "VALUES (?, ?)",
                    (event_id_str, processed_at),
                )
                await conn.execute("COMMIT")
                return False

            # 3. Increment the counter, advance last_clicked_at only when
            #    the event timestamp is newer than what we already stored,
            #    and mark the event as processed.
            await conn.execute(
                "INSERT INTO analytics "
                "(short_code, click_count, last_clicked_at) "
                "VALUES (?, 1, ?) "
                "ON CONFLICT(short_code) DO UPDATE SET "
                "  click_count = click_count + 1, "
                "  last_clicked_at = max("
                "      coalesce(last_clicked_at, ''),"
                "      excluded.last_clicked_at"
                "  )",
                (code_str, occurred_str),
            )
            await conn.execute(
                "INSERT INTO processed_events (event_id, processed_at) "
                "VALUES (?, ?)",
                (event_id_str, processed_at),
            )
            await conn.execute("COMMIT")
            return True
        except Exception:
            await self._safe_rollback(conn)
            raise

    async def record_failed_event(
        self,
        event_id: Any,
        short_code: Any,
        occurred_at: datetime,
        failed_at: datetime,
        reason: str,
    ) -> None:
        """Persist a terminally failed projection for operator diagnostics.

        Called by the projector after retries are exhausted (Requirements 4.7,
        9.4, 9.5). Re-recording an existing ``event_id`` overwrites the prior
        row so the diagnostic always reflects the latest failure.
        """

        conn = self._require_conn()
        await conn.execute(
            "INSERT OR REPLACE INTO failed_events "
            "(event_id, short_code, occurred_at, failed_at, reason) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                _coerce_event_id(event_id),
                _coerce_short_code(short_code),
                _to_iso(occurred_at),
                _to_iso(failed_at),
                str(reason),
            ),
        )

    # -- helpers ----------------------------------------------------------

    @staticmethod
    async def _safe_rollback(conn: aiosqlite.Connection) -> None:
        """Best-effort rollback after a transaction body raises.

        SQLite may have already aborted the transaction (for example on a
        constraint violation) in which case ``ROLLBACK`` raises. We swallow
        that secondary error so the original exception is the one that
        propagates.
        """

        try:
            await conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
