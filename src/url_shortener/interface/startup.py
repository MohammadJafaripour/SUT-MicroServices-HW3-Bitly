"""Startup helpers and degraded-mode app for the URL Shortener interface layer.

Implements the boot sequence from the design's *Startup Sequence* section and
the post-startup degraded-mode behaviour triggered by a durable commit failure.

Two responsibilities live here:

* :func:`open_repositories` is the async helper called by the application
  entry point during boot. It opens both the Write_DB and the Read_DB,
  each within a 30-second budget, ensures the schema, and re-raises any
  failure (timeout, missing parent directory, corrupt file, schema-bootstrap
  error surfaced as a SQLite operational error) as :class:`StartupError`.
  The application entry point catches :class:`StartupError`, logs it, and
  refuses to bind the HTTP server (Requirements 6.7, 6.8, 7.4, 7.5).

* :func:`build_degraded_app` returns a FastAPI app whose every route returns
  HTTP 503 with the standard JSON error envelope. The application entry
  point swaps in this app when the post-startup degraded mode is entered
  after a durable commit failure (Requirement 7.6); it is also useful as
  the fallback ASGI app when ``open_repositories`` fails but the process
  is forced to keep listening (Requirement 7.5).

References:
    Requirements: 6.7, 6.8, 7.3, 7.4, 7.5, 7.6
    Design: "Startup Sequence" section
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from pathlib import Path
from typing import Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from url_shortener.infrastructure.read_repository import ReadRepository
from url_shortener.infrastructure.write_repository import WriteRepository

__all__ = [
    "DEFAULT_STARTUP_TIMEOUT_SECONDS",
    "StartupError",
    "build_degraded_app",
    "open_repositories",
]


logger = logging.getLogger(__name__)


DEFAULT_STARTUP_TIMEOUT_SECONDS: float = 30.0
"""Per-database open + ``ensure_schema`` budget (Requirement 6.7)."""


_DEGRADED_DEFAULT_MESSAGE = (
    "The service is temporarily unavailable due to a storage failure. "
    "Please retry shortly."
)

_DEGRADED_HTTP_METHODS = ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class StartupError(RuntimeError):
    """Raised when the boot sequence cannot prepare both SQLite databases.

    The application entry point catches this and refuses to bind the HTTP
    server (Requirements 6.8, 7.5). The exception's ``__cause__`` chain
    preserves the underlying cause (timeout, ``sqlite3.OperationalError``,
    :class:`OSError`, schema-bootstrap failure, ...) for diagnostics.
    """


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------


async def _open_one(
    label: str,
    repo_factory: Callable[[str | Path], Awaitable[object]],
    path: str | Path,
    timeout_seconds: float,
) -> object:
    """Open a single repository within ``timeout_seconds``.

    On timeout, ``OSError``, or any ``sqlite3.Error``, log the file path and
    reason and raise :class:`StartupError` (chained from the underlying
    exception) so the caller can refuse to bind the HTTP server.
    """

    path_str = str(path)
    try:
        return await asyncio.wait_for(
            repo_factory(path),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError as exc:
        logger.error(
            "%s startup timed out after %.0f seconds opening %r",
            label,
            timeout_seconds,
            path_str,
        )
        raise StartupError(
            f"{label} could not be opened within {timeout_seconds:g} seconds: "
            f"path={path_str!r}"
        ) from exc
    except (sqlite3.Error, OSError) as exc:
        logger.error(
            "%s startup failed: path=%r reason=%s",
            label,
            path_str,
            exc,
        )
        raise StartupError(
            f"{label} could not be initialized: path={path_str!r} reason={exc}"
        ) from exc


async def open_repositories(
    write_db_path: str | Path,
    read_db_path: str | Path,
    timeout_seconds: float = DEFAULT_STARTUP_TIMEOUT_SECONDS,
) -> tuple[WriteRepository, ReadRepository]:
    """Open the Write_DB and Read_DB repositories for service startup.

    Each repository is opened (and its schema ensured) within
    ``timeout_seconds`` (default 30s, per Requirement 6.7). Missing files
    are auto-created by the underlying SQLite driver, so a fresh boot
    against absent paths succeeds and the schema is initialized in place
    (Requirement 7.4). Any failure — timeout, missing parent directory,
    unreadable / corrupt file, schema-bootstrap error — is logged with the
    file path and reason and re-raised as :class:`StartupError` so the
    caller can refuse to bind the HTTP server (Requirements 6.8, 7.5). When
    the second open fails after the first has already succeeded, the first
    repository is closed before the error propagates so no SQLite handle
    leaks into a process that is about to exit.

    Args:
        write_db_path: Filesystem path for the Write_DB SQLite file.
        read_db_path: Filesystem path for the Read_DB SQLite file.
        timeout_seconds: Per-database budget for connect + ``ensure_schema``.

    Returns:
        ``(write_repo, read_repo)`` — both connected and schema-ready.

    Raises:
        StartupError: The application entry point should catch this, log it,
            and refuse to bind the HTTP server.
    """

    write_repo = await _open_one(
        "Write_DB",
        WriteRepository.open,
        write_db_path,
        timeout_seconds,
    )

    try:
        read_repo = await _open_one(
            "Read_DB",
            ReadRepository.open,
            read_db_path,
            timeout_seconds,
        )
    except StartupError:
        # The Write_DB is open but the Read_DB failed: release the Write_DB
        # connection so the process exits without a dangling SQLite handle.
        try:
            await write_repo.close()
        except Exception:  # pragma: no cover - best-effort cleanup path
            logger.exception(
                "Failed to close Write_DB during startup rollback"
            )
        raise

    return write_repo, read_repo  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Degraded-mode app
# ---------------------------------------------------------------------------


def build_degraded_app(
    *,
    message: str = _DEGRADED_DEFAULT_MESSAGE,
) -> FastAPI:
    """Build a FastAPI app that returns HTTP 503 for every request.

    Every method on every path is mapped to a single catch-all handler that
    returns the standard JSON error envelope ``{"error":
    "ServiceUnavailable", "message": ...}`` with status code 503.

    Used in two scenarios:

    * As the *post-startup degraded mode* after a durable commit failure
      (Requirement 7.6): the entry point swaps the live router for this
      app so subsequent traffic is rejected cleanly while operators
      investigate.
    * As the fallback ASGI app when the boot sequence fails but the
      process is forced to keep listening (Requirement 7.5). The preferred
      behaviour in that case is to refuse to bind at all (Requirements
      6.8, 7.5), but if the deployment environment cannot honour that, this
      app keeps every response shaped like a normal API error.

    Args:
        message: Optional override for the human-readable ``message`` field
            in the JSON error envelope.
    """

    app = FastAPI(
        title="URL Shortener (degraded mode)",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    payload = {"error": "ServiceUnavailable", "message": message}

    async def _degraded(request: Request) -> JSONResponse:
        return JSONResponse(payload, status_code=503)

    # FastAPI's path converter does not match the empty path, so register
    # both "/" and "/{path:path}" against the same handler so every URL
    # responds with 503.
    app.add_api_route(
        "/",
        _degraded,
        methods=_DEGRADED_HTTP_METHODS,
        include_in_schema=False,
    )
    app.add_api_route(
        "/{path:path}",
        _degraded,
        methods=_DEGRADED_HTTP_METHODS,
        include_in_schema=False,
    )

    return app
