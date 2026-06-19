"""Application entry point for the URL Shortener service.

This module composes every concrete collaborator the design lays out and
returns a fully wired :class:`fastapi.FastAPI` application:

* :class:`Clock` and :class:`ShortCodeGenerator` from the infrastructure
  layer, both stateless singletons shared by every handler.
* :class:`EventBus` (in-process, ``asyncio.Queue``-backed) used by the
  command handlers to emit domain events and by the projector to drain
  them (Requirements 4.1, 9.3).
* :class:`WriteRepository` and :class:`ReadRepository`, opened during the
  lifespan startup via :func:`open_repositories` so the 30-second
  per-database budget from Requirements 6.7 / 6.8 is enforced and a
  failure aborts startup before the HTTP server is bound (Req 7.5).
* The four use-case handlers (``CreateLinkHandler``,
  ``DeactivateLinkHandler``, ``ResolveShortCodeHandler``,
  ``GetAnalyticsHandler``) and the :class:`Projector`. The projector is
  started as an ``asyncio`` background task on app startup and cancelled
  cleanly on shutdown, so the Read_DB converges with Write_DB commits
  while requests are served (Requirements 9.1, 9.2).
* The FastAPI app itself, with the protocol handlers from
  :mod:`url_shortener.interface.middleware` applied (415 / 404 / 405 /
  400 / 500 envelopes from Requirement 8) and the route table from
  :mod:`url_shortener.interface.routes` mounted via :func:`build_router`.

The lifespan also exposes an operator-facing
``GET /metrics/projection-lag`` endpoint that returns the projector's
in-memory diagnostic snapshot (Requirement 9.5).

Configuration
-------------

``WRITE_DB_PATH`` and ``READ_DB_PATH`` are read from the environment when
not supplied as arguments to :func:`create_app`. Both paths are resolved
to absolute filesystem paths and compared for equality; identical paths
abort startup with :class:`StartupError` so the two SQLite files are
guaranteed to live on non-identical absolute paths (Requirement 6.3).
``BASE_URL`` is read from the environment with a sensible default and
used when synthesising the public short link URL returned by
``POST /links`` (Requirement 1.2).

Wiring strategy
---------------

The four use-case handlers depend on the open repositories, but the
repositories can only be opened inside the async lifespan. The router
must, however, be registered on the FastAPI app *before* the app starts
serving traffic. To bridge that gap, this module wires the router with
:class:`_HandlerProxy` placeholders and binds the proxies to the real
handlers when the lifespan startup runs. The proxies forward exactly the
single ``handle(...)`` call that the route closures issue, so the routes
remain unchanged.

References:
    Requirements: 1.2, 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 6.7, 6.8, 7.5, 8.x,
                  9.1, 9.2, 9.5
    Design: "Process Topology", "Startup Sequence", and
            "Components and Interfaces" sections
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from url_shortener.application.create_link import CreateLinkHandler
from url_shortener.application.deactivate_link import DeactivateLinkHandler
from url_shortener.application.get_analytics import GetAnalyticsHandler
from url_shortener.application.projector import Projector
from url_shortener.application.resolve_short_code import ResolveShortCodeHandler
from url_shortener.infrastructure.clock import Clock
from url_shortener.infrastructure.event_bus import EventBus
from url_shortener.infrastructure.short_code_generator import ShortCodeGenerator
from url_shortener.interface.middleware import apply_protocol_handlers
from url_shortener.interface.openapi_docs import (
    API_DESCRIPTION,
    PROJECTION_LAG_DOCS,
    TAGS_METADATA,
)
from url_shortener.interface.routes import build_router
from url_shortener.interface.startup import StartupError, open_repositories

__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_READ_DB_PATH",
    "DEFAULT_WRITE_DB_PATH",
    "create_app",
]


logger = logging.getLogger(__name__)


# Defaults applied when neither an argument nor an environment variable
# supplies a value. Relative paths are resolved against the process's
# working directory at boot time.
DEFAULT_WRITE_DB_PATH: str = "./write.db"
DEFAULT_READ_DB_PATH: str = "./read.db"
DEFAULT_BASE_URL: str = "https://short.example"


# ---------------------------------------------------------------------------
# Handler proxy
# ---------------------------------------------------------------------------


class _HandlerProxy:
    """Mutable forwarder used to bind routes to handlers after lifespan startup.

    The router defined in :mod:`url_shortener.interface.routes` only ever
    invokes ``await handler.handle(...)`` on each handler it receives.
    Constructing the router therefore only requires an object whose
    ``handle`` method is a coroutine forwarding to the real handler. This
    proxy is that object: it is assembled at :func:`create_app` time, the
    router is built around it, and the lifespan startup binds it to the
    fully constructed handler once the repositories are open.
    """

    __slots__ = ("_delegate", "_name")

    def __init__(self, name: str) -> None:
        self._delegate: Any = None
        self._name = name

    def set_delegate(self, delegate: Any) -> None:
        """Bind the real handler. Subsequent ``handle`` calls forward to it."""

        self._delegate = delegate

    def clear(self) -> None:
        """Drop the binding so a stale handler cannot be invoked after shutdown."""

        self._delegate = None

    async def handle(self, *args: Any, **kwargs: Any) -> Any:
        """Forward to the bound handler's ``handle`` coroutine.

        Raises :class:`RuntimeError` when called before the lifespan
        startup has populated the proxy. In normal operation this never
        happens because FastAPI runs the lifespan before serving the
        first request; the guard exists so unit tests that bypass the
        lifespan get a clear error rather than ``AttributeError`` from a
        ``None`` delegate.
        """

        if self._delegate is None:
            raise RuntimeError(
                f"{self._name} is not initialized; the application "
                "lifespan startup has not run yet."
            )
        return await self._delegate.handle(*args, **kwargs)


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def _resolve_db_paths(
    write_db_path: str | os.PathLike[str] | None,
    read_db_path: str | os.PathLike[str] | None,
) -> tuple[Path, Path]:
    """Resolve and validate the Write_DB / Read_DB filesystem paths.

    Either argument may be ``None``, in which case the corresponding
    environment variable (``WRITE_DB_PATH`` / ``READ_DB_PATH``) is
    consulted, falling back to the module-level defaults. Both paths are
    expanded (``~``) and resolved to absolute paths so symlinked or
    relative inputs that point at the same file are caught by the
    equality check.

    Raises:
        StartupError: When the two resolved paths are identical. CQRS
            separation requires the Write_DB and the Read_DB to live in
            non-identical SQLite files (Requirement 6.3); aborting here
            -- before any connection is opened -- is the cheapest way to
            enforce that invariant.
    """

    raw_write = (
        write_db_path
        if write_db_path is not None
        else os.environ.get("WRITE_DB_PATH", DEFAULT_WRITE_DB_PATH)
    )
    raw_read = (
        read_db_path
        if read_db_path is not None
        else os.environ.get("READ_DB_PATH", DEFAULT_READ_DB_PATH)
    )

    write_path = Path(raw_write).expanduser().resolve()
    read_path = Path(raw_read).expanduser().resolve()

    if write_path == read_path:
        raise StartupError(
            "WRITE_DB_PATH and READ_DB_PATH must point to different files; "
            f"both resolved to {write_path!s}"
        )

    return write_path, read_path


def _resolve_base_url(base_url: str | None) -> str:
    """Resolve the public ``base_url`` used by ``POST /links`` responses.

    Argument > environment > default. A trailing slash, if present, is
    preserved here and stripped by :class:`CreateLinkHandler` itself, so
    callers can pass either form without a behavioural change.
    """

    if base_url is not None:
        return base_url
    return os.environ.get("BASE_URL", DEFAULT_BASE_URL)


# ---------------------------------------------------------------------------
# Diagnostic serialisation
# ---------------------------------------------------------------------------


def _jsonify_diagnostics(diagnostics: dict[str, Any]) -> dict[str, Any]:
    """Render the projector's diagnostic snapshot as JSON-friendly values.

    The projector exposes raw :class:`datetime` objects on its failed-events
    records so in-process callers can keep them. The metrics endpoint
    converts each datetime to a UTC ISO-8601 string so the response is
    portable across HTTP clients.
    """

    out: dict[str, Any] = dict(diagnostics)
    failed_events: list[dict[str, Any]] = []
    for entry in diagnostics.get("failed_events", []) or []:
        rendered: dict[str, Any] = dict(entry)
        for key in ("occurred_at", "failed_at"):
            value = rendered.get(key)
            if isinstance(value, datetime):
                rendered[key] = value.isoformat()
        failed_events.append(rendered)
    out["failed_events"] = failed_events
    return out


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------


def create_app(
    write_db_path: str | os.PathLike[str] | None = None,
    read_db_path: str | os.PathLike[str] | None = None,
    base_url: str | None = None,
) -> FastAPI:
    """Compose the URL Shortener FastAPI application.

    Wires every collaborator described in the design's
    *Components and Interfaces* section into a single FastAPI app:

    * Stateless singletons (Clock, ShortCodeGenerator, EventBus) are
      built lazily inside the lifespan so each created app instance gets
      its own, isolated copies.
    * Repositories are opened via :func:`open_repositories`, which
      enforces the 30-second per-database budget and re-raises any
      failure as :class:`StartupError` (Req 6.7 / 6.8 / 7.5).
    * The four use-case handlers are constructed against the open
      repositories and bound to the proxies the router was built with.
    * The :class:`Projector` is started as an ``asyncio`` background
      task and cancelled cleanly on shutdown.

    Args:
        write_db_path: Filesystem path for the Write_DB SQLite file.
            When ``None``, ``WRITE_DB_PATH`` is read from the environment;
            falling back to ``./write.db``.
        read_db_path: Filesystem path for the Read_DB SQLite file.
            When ``None``, ``READ_DB_PATH`` is read from the environment;
            falling back to ``./read.db``.
        base_url: Public base URL prepended to the short code in the
            ``POST /links`` response. When ``None``, ``BASE_URL`` is read
            from the environment; falling back to
            ``https://short.example``.

    Returns:
        A :class:`fastapi.FastAPI` instance ready to be served by an ASGI
        server (e.g. uvicorn). The app's lifespan handles repository
        startup / shutdown and projector lifecycle automatically.

    Raises:
        StartupError: When the resolved Write_DB and Read_DB paths are
            identical (Requirement 6.3). The check runs synchronously
            before any FastAPI machinery is touched so the error
            surfaces immediately to the caller of :func:`create_app`.
    """

    write_path, read_path = _resolve_db_paths(write_db_path, read_db_path)
    resolved_base_url = _resolve_base_url(base_url)

    # Proxies are bound by the lifespan; the router only ever calls
    # ``proxy.handle(...)`` so duck typing is sufficient. The
    # ``type: ignore[arg-type]`` suppressions on ``build_router`` below
    # reflect that intentional decoupling.
    create_proxy = _HandlerProxy("CreateLinkHandler")
    deactivate_proxy = _HandlerProxy("DeactivateLinkHandler")
    resolve_proxy = _HandlerProxy("ResolveShortCodeHandler")
    analytics_proxy = _HandlerProxy("GetAnalyticsHandler")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # 1. Open both SQLite databases. ``open_repositories`` enforces
        #    the per-database 30s budget and ensures the schema; any
        #    failure propagates as ``StartupError`` so the ASGI server
        #    aborts startup rather than binding a broken process
        #    (Requirements 6.7, 6.8, 7.5).
        write_repo, read_repo = await open_repositories(write_path, read_path)

        try:
            # 2. Build stateless collaborators and the four handlers.
            clock = Clock()
            event_bus = EventBus()
            short_code_generator = ShortCodeGenerator()

            create_handler = CreateLinkHandler(
                clock=clock,
                short_code_generator=short_code_generator,
                write_repository=write_repo,
                event_bus=event_bus,
                base_url=resolved_base_url,
            )
            deactivate_handler = DeactivateLinkHandler(
                clock=clock,
                write_repo=write_repo,
                event_bus=event_bus,
            )
            resolve_handler = ResolveShortCodeHandler(
                read_repo=read_repo,
                event_bus=event_bus,
                clock=clock,
            )
            analytics_handler = GetAnalyticsHandler(
                read_repository=read_repo,
            )

            # 3. Bind the proxies the router was wired with so requests
            #    flowing through the route closures reach the real
            #    handlers.
            create_proxy.set_delegate(create_handler)
            deactivate_proxy.set_delegate(deactivate_handler)
            resolve_proxy.set_delegate(resolve_handler)
            analytics_proxy.set_delegate(analytics_handler)

            # 4. Build the projector and start it as an asyncio task so
            #    the Read_DB converges with Write_DB commits while the
            #    API serves requests (Requirements 9.1, 9.2). Naming the
            #    task makes the projector easy to spot in
            #    ``asyncio.all_tasks()`` dumps during diagnostics.
            projector = Projector(
                event_bus=event_bus,
                read_repo=read_repo,
                clock=clock,
            )
            projector_task = asyncio.create_task(
                projector.run(), name="url-shortener-projector"
            )
        except BaseException:
            # If we fail between opening the repos and starting the
            # projector, close the repos so SQLite handles do not leak.
            await _safe_close(write_repo, label="Write_DB")
            await _safe_close(read_repo, label="Read_DB")
            create_proxy.clear()
            deactivate_proxy.clear()
            resolve_proxy.clear()
            analytics_proxy.clear()
            raise

        # Expose state on ``app.state`` so the metrics endpoint and any
        # external test harness can introspect the live process.
        app.state.write_repo = write_repo
        app.state.read_repo = read_repo
        app.state.event_bus = event_bus
        app.state.projector = projector
        app.state.projector_task = projector_task
        app.state.write_db_path = str(write_path)
        app.state.read_db_path = str(read_path)
        app.state.base_url = resolved_base_url

        logger.info(
            "url_shortener.startup_complete write_db=%s read_db=%s base_url=%s",
            write_path,
            read_path,
            resolved_base_url,
        )

        try:
            yield
        finally:
            # ----- Shutdown -----
            # 1. Cancel the projector task and await it so the consumer
            #    loop exits before the Read_DB connection is closed.
            #    ``Projector.run`` swallows ``CancelledError`` itself, so
            #    awaiting normally returns ``None``; we still guard
            #    against an unexpected exception so the rest of the
            #    cleanup runs.
            projector_task.cancel()
            try:
                await projector_task
            except asyncio.CancelledError:
                pass
            except Exception:  # pragma: no cover - defensive
                logger.exception("url_shortener.projector_run_failed")

            # 2. Drop handler bindings so a stale repository handle
            #    cannot be reused if the same proxy objects are revived.
            create_proxy.clear()
            deactivate_proxy.clear()
            resolve_proxy.clear()
            analytics_proxy.clear()

            # 3. Close the SQLite connections. Errors are logged and
            #    swallowed because shutdown must always make progress;
            #    the OS will reclaim the file descriptors regardless.
            await _safe_close(write_repo, label="Write_DB")
            await _safe_close(read_repo, label="Read_DB")

            logger.info("url_shortener.shutdown_complete")

    app = FastAPI(
        title="URL Shortener and Analytics",
        version="0.1.0",
        description=API_DESCRIPTION,
        openapi_tags=TAGS_METADATA,
        contact={
            "name": "URL Shortener Service",
            "url": "https://github.com/example/url-shortener",
        },
        license_info={"name": "MIT"},
        lifespan=lifespan,
    )

    # 1. Apply HTTP-protocol concerns: 415 / 405 / 404 / 400 / 500 envelopes
    #    plus the unhandled-exception safety net (Requirement 8.x).
    apply_protocol_handlers(app)

    # 2. Register the operator metrics endpoint *before* mounting the
    #    router so the FastAPI matcher cannot mistake it for the
    #    catch-all ``GET /{short_code}`` redirect. ``/metrics/projection-lag``
    #    has two path segments and ``/{short_code}`` has one, so the two
    #    cannot collide -- but explicit ordering keeps the intent obvious
    #    if the redirect path ever evolves.
    @app.get("/metrics/projection-lag", **PROJECTION_LAG_DOCS)
    async def projection_lag() -> JSONResponse:
        """Return the projector's in-memory diagnostic snapshot (Req 9.5)."""

        projector: Projector | None = getattr(app.state, "projector", None)
        if projector is None:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "ServiceUnavailable",
                    "message": "Projector is not initialized.",
                },
            )
        return JSONResponse(
            status_code=200,
            content=_jsonify_diagnostics(projector.diagnostics),
        )

    # 3. Mount the route table. The proxies stand in for the real
    #    handlers until the lifespan startup binds them.
    app.include_router(
        build_router(
            create_proxy,  # type: ignore[arg-type]
            deactivate_proxy,  # type: ignore[arg-type]
            resolve_proxy,  # type: ignore[arg-type]
            analytics_proxy,  # type: ignore[arg-type]
        )
    )

    return app


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


async def _safe_close(repo: Any, *, label: str) -> None:
    """Best-effort ``await repo.close()`` that never raises.

    Used during shutdown and during the lifespan rollback path so that a
    failure in one cleanup step does not prevent subsequent steps from
    running. The repository's close error is logged with the label so
    operators can correlate it with the lifecycle event.
    """

    if repo is None:
        return
    try:
        await repo.close()
    except Exception:  # pragma: no cover - shutdown best-effort
        logger.exception("url_shortener.%s_close_failed", label)
