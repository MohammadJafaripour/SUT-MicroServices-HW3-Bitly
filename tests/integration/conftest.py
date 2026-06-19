"""Shared fixtures for the URL Shortener integration tests.

The integration suite exercises the full FastAPI app composed by
:func:`url_shortener.app.create_app` against temporary SQLite files. Two
realities make the fixtures here non-trivial:

1. ``httpx.AsyncClient(transport=httpx.ASGITransport(app=...))`` does *not*
   drive the ASGI lifespan protocol, so the lifespan startup that opens the
   Write_DB / Read_DB connections and starts the projector task never runs
   when the client is used naively. We therefore wrap the app in
   :class:`asgi_lifespan.LifespanManager`, which sends the ``lifespan.startup``
   and ``lifespan.shutdown`` messages itself before / after the test body.

2. The CQRS flow is asynchronous: ``POST /links`` commits to the Write_DB
   immediately, but the corresponding ``link_view`` row only appears in the
   Read_DB after the projector consumes the ``LinkCreated`` event. The
   :func:`wait_for` helper exposed here lets each test poll a predicate
   against the running app, bounded by the 5-second eventual-consistency
   budget the design commits to (Requirement 9.1).

Every test in this directory gets:

* ``app_factory`` -- a callable that builds a fresh FastAPI app pointed at
  the test's ``tmp_path`` SQLite files, returning the app *without* running
  its lifespan. Useful for the persistence-restart test that needs to drive
  multiple lifespans against the same files.
* ``app`` -- a FastAPI app whose lifespan has already started; teardown
  shuts it down cleanly.
* ``client`` -- an :class:`httpx.AsyncClient` bound to that running app via
  ``ASGITransport``. ``follow_redirects=False`` so redirect tests can
  inspect the 302 response.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable

import httpx
import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from fastapi import FastAPI

from url_shortener.app import create_app


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# Eventual-consistency budget: design commits to p95 <= 5s for the
# Write_DB -> Read_DB visibility delay (Requirement 9.1). Tests poll up to
# this bound before declaring a failure so a slow CI box does not flake on
# the projector lag.
EVENTUAL_CONSISTENCY_TIMEOUT_SECONDS: float = 5.0

# Sub-second polling interval keeps round-trip overhead negligible while
# still letting the projector's ``asyncio.Queue`` drain between checks.
DEFAULT_POLL_INTERVAL_SECONDS: float = 0.02


async def wait_for(
    predicate: Callable[[], Awaitable[bool]],
    *,
    timeout: float = EVENTUAL_CONSISTENCY_TIMEOUT_SECONDS,
    interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
    description: str = "predicate",
) -> None:
    """Poll ``predicate`` until it returns ``True`` or ``timeout`` elapses.

    ``predicate`` is an async callable so callers can issue HTTP requests
    against the running FastAPI app while waiting. The function raises
    :class:`AssertionError` on timeout so a stalled projector surfaces as a
    clear test failure rather than an opaque hang.

    Args:
        predicate: Async callable returning ``True`` when the awaited
            condition holds.
        timeout: Upper bound, in seconds. Defaults to the design's
            eventual-consistency budget.
        interval: Sleep between polls.
        description: Human-readable description used in the timeout error.
    """

    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while True:
        if await predicate():
            return
        if loop.time() >= deadline:
            raise AssertionError(
                f"Timed out after {timeout:g}s waiting for {description}"
            )
        await asyncio.sleep(interval)


async def drain_event_bus(app: FastAPI, *, timeout: float = 5.0) -> None:
    """Block until every event published so far has been consumed.

    The :class:`~url_shortener.infrastructure.event_bus.EventBus` is backed
    by an :class:`asyncio.Queue`, and the projector subscriber calls
    ``task_done()`` after each event finishes (or fails terminally). Joining
    the queue therefore blocks until the projector has caught up to the
    most recent ``publish`` call -- exactly the synchronisation point the
    "replay the same event twice" idempotency test needs.

    Reaching for ``EventBus._queue`` is private-attribute access on
    purpose: integration tests are the right place to peek at internals
    when the alternative is brittle, polling-based assertions.
    """

    bus = app.state.event_bus
    await asyncio.wait_for(bus._queue.join(), timeout=timeout)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


AppFactory = Callable[..., FastAPI]


@pytest.fixture
def app_factory(tmp_path: Path) -> AppFactory:
    """Return a callable that builds an unstarted FastAPI app.

    Defaults the Write_DB and Read_DB to ``tmp_path`` so each test gets its
    own pair of SQLite files. Callers can override the paths to share
    storage across multiple lifespans (e.g. the persistence-restart test).
    """

    def _factory(
        *,
        write_db_path: str | Path | None = None,
        read_db_path: str | Path | None = None,
        base_url: str = "https://short.example",
    ) -> FastAPI:
        return create_app(
            write_db_path=str(write_db_path or tmp_path / "write.db"),
            read_db_path=str(read_db_path or tmp_path / "read.db"),
            base_url=base_url,
        )

    return _factory


@pytest_asyncio.fixture
async def app(app_factory: AppFactory) -> AsyncIterator[FastAPI]:
    """A FastAPI app whose lifespan has already started.

    :class:`LifespanManager` drives the ASGI ``lifespan.startup`` /
    ``lifespan.shutdown`` messages, so by the time control reaches the test
    body the projector task is running, both repositories are open, and
    ``app.state`` is populated.
    """

    instance = app_factory()
    async with LifespanManager(instance):
        yield instance


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """An ``httpx.AsyncClient`` bound to the running app via ASGI.

    ``follow_redirects=False`` lets redirect tests inspect the 302 + Location
    pair without the client transparently chasing the URL.
    """

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        follow_redirects=False,
    ) as http_client:
        yield http_client
