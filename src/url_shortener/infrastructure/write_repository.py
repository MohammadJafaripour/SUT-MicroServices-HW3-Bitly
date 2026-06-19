"""Async SQLite-backed Write_DB repository for the URL Shortener.

The :class:`WriteRepository` owns a single ``aiosqlite`` connection to
``write.db`` and provides the operations the command-side handlers
(:class:`CreateLinkHandler`, :class:`DeactivateLinkHandler`) need to load and
mutate the :class:`Link` aggregate.

Design constraints implemented here:

* The connection is opened in WAL journal mode with ``PRAGMA synchronous=FULL``
  so that every command commit is durable across process termination
  (Requirements 7.1, 7.4).
* The schema is created on connect and is also exposed via the public
  :meth:`ensure_schema` startup helper so the boot sequence can fail fast
  before binding the HTTP server (Requirement 7.4).
* :meth:`insert_link` translates SQLite's ``UNIQUE`` violation into the
  domain-friendly :class:`ShortCodeCollisionError`, which the
  :class:`CreateLinkHandler` retry loop catches when iterating short-code
  candidates (Requirements 1.1, 1.3, 6.1).
* :meth:`find_by_code` reconstructs a :class:`Link` aggregate, passing values
  through :class:`ShortCode` / :class:`LongURL` so any row that violates the
  domain invariants surfaces as a value-object error rather than silently
  corrupting downstream callers (Requirements 2.1, 2.6).
* :meth:`update_status` performs the lifecycle write executed by
  :class:`DeactivateLinkHandler` after :meth:`Link.deactivate`
  (Requirement 2.1).

References:
    Requirements: 1.1, 2.1, 6.1, 6.3, 7.1, 7.4
    Design: "Write_DB" schema and "WriteRepository" sections
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID  # noqa: F401  (kept for parity with ReadRepository helpers)

import aiosqlite

from url_shortener.domain.link import Link
from url_shortener.domain.value_objects import LinkStatus, LongURL, ShortCode

__all__ = [
    "ShortCodeCollisionError",
    "WriteRepository",
]


# ---------------------------------------------------------------------------
# Public errors
# ---------------------------------------------------------------------------


class ShortCodeCollisionError(RuntimeError):
    """Raised by :meth:`WriteRepository.insert_link` when the row's
    ``short_code`` collides with an existing primary-key value.

    The :class:`CreateLinkHandler` catches this to drive its bounded retry
    loop over freshly generated short codes (Requirement 1.3).
    """

    def __init__(self, short_code: str) -> None:
        super().__init__(f"short_code {short_code!r} already exists")
        self.short_code = short_code


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

_LINKS_DDL = """
CREATE TABLE IF NOT EXISTS links (
    short_code      TEXT PRIMARY KEY
                    CHECK (length(short_code) BETWEEN 7 AND 10),
    long_url        TEXT NOT NULL
                    CHECK (length(long_url) BETWEEN 1 AND 2048),
    status          TEXT NOT NULL
                    CHECK (status IN ('active', 'inactive')),
    created_at      TEXT NOT NULL,
    deactivated_at  TEXT
)
"""

_LINKS_STATUS_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS idx_links_status ON links(status)
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _to_iso(dt: datetime) -> str:
    """Render a ``datetime`` as a UTC, fixed-width ISO-8601 string.

    Naive datetimes are assumed to already be in UTC. Aware datetimes are
    normalized to UTC. The output uses microsecond precision and a ``Z``
    suffix so string comparison coincides with chronological ordering, which
    matches the format used by :mod:`read_repository`.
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
    """Accept either a :class:`ShortCode` value object or a plain ``str``."""

    return str(code)


def _coerce_status(status: Any) -> str:
    if isinstance(status, LinkStatus):
        return status.value
    return str(status)


def _is_unique_violation(exc: sqlite3.IntegrityError) -> bool:
    """Return ``True`` when ``exc`` reports a UNIQUE / PRIMARY KEY violation.

    SQLite's :class:`sqlite3.IntegrityError` is overloaded across NOT NULL,
    CHECK, UNIQUE, and FOREIGN KEY violations. The error message is the only
    portable signal that distinguishes them, so we match on the substrings
    SQLite uses for the unique family.
    """

    message = str(exc).lower()
    return "unique constraint failed" in message or "primary key" in message


# ---------------------------------------------------------------------------
# Repository
# ---------------------------------------------------------------------------


class WriteRepository:
    """Async repository over a single ``aiosqlite`` connection to ``write.db``.

    The connection runs in autocommit mode (``isolation_level=None``); each
    public method issues a single SQL statement that SQLite implicitly wraps
    in its own transaction, which keeps every command-side mutation atomic
    and durable under ``PRAGMA synchronous=FULL`` (Requirement 7.1).
    """

    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        self._conn: aiosqlite.Connection | None = None

    # -- lifecycle --------------------------------------------------------

    @classmethod
    async def open(cls, path: str | Path) -> "WriteRepository":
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

    async def __aenter__(self) -> "WriteRepository":
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def ensure_schema(self) -> None:
        """Create the Write_DB tables and indexes if they do not yet exist.

        :meth:`connect` already calls this internally; the public method
        exists so that startup helpers and tests can invoke it explicitly
        (Requirement 7.4).
        """

        conn = self._require_conn()
        await self._ensure_schema(conn)

    @staticmethod
    async def _ensure_schema(conn: aiosqlite.Connection) -> None:
        await conn.execute(_LINKS_DDL)
        await conn.execute(_LINKS_STATUS_INDEX_DDL)
        # Validate that the existing ``links`` table actually has the
        # columns the application expects. ``CREATE TABLE IF NOT EXISTS``
        # is a no-op when a table by that name already exists -- it does
        # not check that its schema matches. A pre-existing file with an
        # incompatible ``links`` definition (for example, a single
        # ``id`` column) would otherwise survive startup and only fail
        # later at INSERT / SELECT time. Probe each required column with
        # a ``LIMIT 0`` query so a missing column raises immediately and
        # the boot sequence fails fast (Requirement 7.5).
        await conn.execute(
            "SELECT short_code, long_url, status, created_at, deactivated_at "
            "FROM links LIMIT 0"
        )

    # -- internals --------------------------------------------------------

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError(
                "WriteRepository is not connected; call connect() or use "
                "WriteRepository.open(...) before issuing queries."
            )
        return self._conn

    # -- write paths ------------------------------------------------------

    async def insert_link(self, link: Link) -> None:
        """Insert a freshly created :class:`Link` aggregate.

        Args:
            link: The aggregate to persist. ``short_code`` becomes the row's
                primary key; the remaining fields are written as-is. The
                ``deactivated_at`` column is ``NULL`` for active links.

        Raises:
            ShortCodeCollisionError: When the row's ``short_code`` collides
                with an existing primary-key value. The
                :class:`CreateLinkHandler` retry loop expects this exception
                so it can iterate fresh short codes (Requirement 1.3).
        """

        conn = self._require_conn()
        code_str = _coerce_short_code(link.short_code)
        try:
            await conn.execute(
                "INSERT INTO links "
                "(short_code, long_url, status, created_at, deactivated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    code_str,
                    str(link.long_url),
                    _coerce_status(link.status),
                    _to_iso(link.created_at),
                    _to_iso(link.deactivated_at) if link.deactivated_at else None,
                ),
            )
        except sqlite3.IntegrityError as exc:
            if _is_unique_violation(exc):
                raise ShortCodeCollisionError(code_str) from exc
            raise

    async def find_by_code(self, code: Any) -> Link | None:
        """Reconstruct the :class:`Link` aggregate for ``code``.

        Args:
            code: A :class:`ShortCode` value object or its string form.

        Returns:
            The aggregate, or ``None`` when no row exists for ``code``. The
            returned aggregate's ``short_code`` and ``long_url`` are
            re-validated through their value objects, so a row that somehow
            escapes the storage CHECK constraints surfaces as a value-object
            error rather than a silently malformed aggregate.
        """

        conn = self._require_conn()
        code_str = _coerce_short_code(code)
        async with conn.execute(
            "SELECT short_code, long_url, status, created_at, deactivated_at "
            "FROM links WHERE short_code = ?",
            (code_str,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return Link(
            short_code=ShortCode(row[0]),
            long_url=LongURL(row[1]),
            status=LinkStatus(row[2]),
            created_at=_from_iso(row[3]),  # type: ignore[arg-type]
            deactivated_at=_from_iso(row[4]),
        )

    async def update_status(
        self,
        code: Any,
        status: Any,
        deactivated_at: datetime | None,
    ) -> None:
        """Persist a lifecycle transition on an existing ``links`` row.

        Used by :class:`DeactivateLinkHandler` after :meth:`Link.deactivate`
        produces the new status and timestamp. When ``code`` does not match
        an existing row this is a no-op; the handler is responsible for
        detecting the missing-row case via :meth:`find_by_code` before
        calling here (Requirement 2.4).
        """

        conn = self._require_conn()
        await conn.execute(
            "UPDATE links SET status = ?, deactivated_at = ? "
            "WHERE short_code = ?",
            (
                _coerce_status(status),
                _to_iso(deactivated_at) if deactivated_at is not None else None,
                _coerce_short_code(code),
            ),
        )
