# Implementation Plan: URL Shortener and Analytics

## Overview

This plan converts the design into a series of incremental coding tasks for a Python 3.11+ / FastAPI / SQLite (aiosqlite) implementation. Tasks build outward from the Domain layer, then Infrastructure, then Application handlers, then the Projector, and finally the REST interface and end-to-end wiring. Each step builds on the previous one and is verified by automated tests, with checkpoints to confirm everything is wired correctly before moving on.

The implementation language is **Python 3.11+** (as specified by the design). Tests use **pytest** for unit and integration tests. The design does not define a Correctness Properties section, so this plan uses unit and integration tests only.

## Tasks

- [ ] 1. Set up project structure and domain layer
  - [x] 1.1 Create project skeleton and tooling
    - Create directories: `src/url_shortener/{domain,application,infrastructure,interface}` and `tests/{unit,integration}`
    - Add `pyproject.toml` (or `requirements.txt`) with dependencies: `fastapi`, `uvicorn`, `aiosqlite`, `pytest`, `pytest-asyncio`, `httpx`
    - Add `src/url_shortener/__init__.py` package markers and a `conftest.py` for pytest
    - _Requirements: 6.3, 8.1_

  - [x] 1.2 Implement value objects `ShortCode`, `LongURL`, `LinkStatus`
    - Create `src/url_shortener/domain/value_objects.py` with frozen dataclasses
    - `ShortCode` enforces 7–10 chars from `[A-Za-z0-9]`; raise `InvalidShortCodeError` otherwise
    - `LongURL` enforces 1–2048 chars, scheme ∈ `{http, https}`, non-empty host; raise `InvalidLongURLError` otherwise
    - `LinkStatus` enum with `ACTIVE`, `INACTIVE`
    - _Requirements: 1.1, 1.5, 2.6, 3.7, 5.5_

  - [x] 1.3 Implement domain events
    - Create `src/url_shortener/domain/events.py` with frozen dataclasses `DomainEvent`, `LinkCreated`, `LinkDeactivated`, `LinkClicked`
    - Each event carries `event_id: UUID` and `occurred_at: datetime`
    - `LinkCreated`/`LinkDeactivated` carry `short_code` (and `long_url` for created); `LinkClicked` also carries `request_metadata: dict`
    - _Requirements: 1.4, 2.2, 3.2, 4.8, 9.6_

  - [x] 1.4 Implement `Link` aggregate
    - Create `src/url_shortener/domain/link.py`
    - `Link.create(short_code, long_url, now) -> (Link, LinkCreated)` initializes status `ACTIVE`
    - `link.deactivate(now) -> LinkDeactivated`; raise `LinkAlreadyInactiveError` when already `INACTIVE`
    - Preserve `short_code`, `long_url`, `created_at` on deactivation
    - _Requirements: 1.1, 2.1, 2.5, 2.7_

  - [-] 1.5 Write unit tests for value objects and `Link` aggregate
    - Cover valid and invalid `ShortCode` / `LongURL` inputs, scheme/host/length boundaries
    - Cover `Link.create` and `link.deactivate` happy path and `LinkAlreadyInactiveError`
    - _Requirements: 1.1, 1.5, 2.5, 2.6, 2.7, 3.7, 5.5_

- [ ] 2. Implement infrastructure layer
  - [x] 2.1 Implement `Clock` and `ShortCodeGenerator`
    - Create `src/url_shortener/infrastructure/clock.py` with `Clock.now() -> datetime` returning UTC time
    - Create `src/url_shortener/infrastructure/short_code_generator.py` with `generate() -> ShortCode` (uniform random length in `[7, 10]`, alphabet `[A-Za-z0-9]`)
    - _Requirements: 1.1, 1.3_

  - [-] 2.2 Implement `WriteRepository` and Write_DB schema
    - Create `src/url_shortener/infrastructure/write_repository.py` opening `write.db` in WAL mode with `PRAGMA synchronous=FULL`
    - On startup helper `ensure_schema()`, create `links` table with CHECK constraints from the design
    - Methods: `insert_link(link)` (raise `ShortCodeCollisionError` on UNIQUE violation), `find_by_code(code)`, `update_status(code, status, deactivated_at)`
    - _Requirements: 1.1, 2.1, 6.1, 6.3, 7.1, 7.4_

  - [x] 2.3 Implement `ReadRepository` and Read_DB schema
    - Create `src/url_shortener/infrastructure/read_repository.py` opening `read.db` in WAL mode with `PRAGMA synchronous=FULL` on writes and a 1-second statement timeout for reads
    - On startup helper `ensure_schema()`, create `link_view`, `analytics`, `processed_events`, `failed_events` tables from the design
    - Methods: `find_link_view(code)`, `find_analytics(code)`, `upsert_link_view(...)`, `set_link_view_status(...)`, `increment_click(code, occurred_at, event_id) -> bool`, `record_failed_event(...)`
    - `increment_click` performs the idempotent transaction: dedupe on `processed_events`, no-op when `link_view` missing, otherwise increment count and `MAX(last_clicked_at, occurred_at)`
    - _Requirements: 3.1, 3.4, 3.5, 3.8, 4.1, 4.2, 4.4, 4.6, 4.8, 5.1, 5.4, 5.6, 6.2, 6.3, 7.2, 7.4, 9.6_

  - [x] 2.4 Implement in-process `EventBus`
    - Create `src/url_shortener/infrastructure/event_bus.py` wrapping `asyncio.Queue`
    - `publish(event)` enqueues; `subscribe()` returns an async iterator
    - Provide an `await_publish(event, timeout)` helper for callers that need a 2-second bound
    - _Requirements: 3.2, 3.3, 4.1, 9.3_

  - [~] 2.5 Write unit tests for infrastructure components
    - `ShortCodeGenerator`: distribution of lengths and alphabet conformance
    - `WriteRepository`: insert/find/update happy path, UNIQUE collision, schema bootstrap
    - `ReadRepository`: insert/find for `link_view` and `analytics`, `increment_click` idempotency on duplicate `event_id`, `MAX(last_clicked_at, occurred_at)` semantics, missing-link no-op, 1-second read timeout returns the configured timeout error
    - `EventBus`: publish/subscribe round-trip and ordering
    - _Requirements: 1.3, 4.1, 4.2, 4.4, 4.8, 3.8, 5.6_

- [ ] 3. Implement application layer (handlers and projector)
  - [~] 3.1 Implement `CreateLinkHandler`
    - Create `src/url_shortener/application/create_link.py`
    - Validate `long_url` via `LongURL` first (400 mapping happens at the interface)
    - Loop up to 5 times generating a code and inserting; on `ShortCodeCollisionError` retry; after 5 attempts raise `ShortCodeGenerationError`
    - On success, publish `LinkCreated` to the EventBus and return `(short_code, full_url)`
    - _Requirements: 1.1, 1.2, 1.3, 1.5_

  - [~] 3.2 Implement `DeactivateLinkHandler`
    - Create `src/url_shortener/application/deactivate_link.py`
    - Validate `short_code` via `ShortCode` first
    - `find_by_code` → raise `LinkNotFoundError` (404 mapping) when absent
    - When already `INACTIVE`, raise `LinkAlreadyInactiveError` (409 mapping)
    - Otherwise mutate via `link.deactivate(now)`, persist via `update_status`, publish `LinkDeactivated`
    - Return `(short_code, "inactive", deactivated_at)`
    - _Requirements: 2.1, 2.3, 2.4, 2.5, 2.6, 2.7_

  - [~] 3.3 Implement `ResolveShortCodeHandler`
    - Create `src/url_shortener/application/resolve_short_code.py`
    - Validate format first (no DB lookup on bad format)
    - `find_link_view` with the 1s read timeout; raise `ReadDbUnavailableError` on timeout/connection failure (503 mapping)
    - `None` → `LinkNotFoundError` (404); `INACTIVE` → `LinkInactiveError` (410)
    - Build the redirect target, then publish `LinkClicked` via `await_publish(timeout=2s)` after the response object is constructed; on publish failure, log and still return the redirect
    - Return `(long_url, click_event_published: bool)` for the interface to map to a 302
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7, 3.8_

  - [~] 3.4 Implement `GetAnalyticsHandler`
    - Create `src/url_shortener/application/get_analytics.py`
    - Validate format first
    - Query `link_view` and `analytics` from `ReadRepository` with the 1s timeout (raise `ReadDbUnavailableError` on timeout)
    - Missing `link_view` → `LinkNotFoundError`
    - Missing analytics row implies `click_count=0`, `last_clicked_at=None`
    - Return `{short_code, long_url, status, click_count, last_clicked_at}`
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6_

  - [~] 3.5 Implement `Projector`
    - Create `src/url_shortener/application/projector.py` as an always-on async consumer of `EventBus.subscribe()`
    - Dispatch `LinkCreated` → `upsert_link_view` + ensure analytics row exists
    - Dispatch `LinkDeactivated` → `set_link_view_status('inactive')`
    - Dispatch `LinkClicked` → call `increment_click(code, occurred_at, event_id)`; on missing link_view treat as discard but still record `event_id` in `processed_events`
    - Retry policy: at least 3 retries with ≥1 second spacing on transient failures; after exhaustion call `record_failed_event(...)` and continue
    - Track per-event publish-to-apply latency; expose via an in-memory diagnostic that the interface layer can read
    - _Requirements: 1.4, 2.2, 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 7.2, 7.6, 9.1, 9.2, 9.3, 9.4, 9.5, 9.6_

  - [~] 3.6 Write unit tests for application handlers and projector
    - `CreateLinkHandler`: invalid URL → validation error; collision retry succeeds within 5 attempts; 6 collisions → `ShortCodeGenerationError`; success path publishes `LinkCreated`
    - `DeactivateLinkHandler`: not-found, already-inactive, success preserves `created_at`/`long_url`
    - `ResolveShortCodeHandler`: bad format short-circuits before any repo call; not-found; inactive; redirect publishes `LinkClicked`; publish-failure still returns the redirect
    - `GetAnalyticsHandler`: bad format short-circuits; not-found; zero-click default; success path
    - `Projector`: idempotency on duplicate `event_id`; missing-link discard; click increments and `last_clicked_at` updates only when newer; retry-then-fail records to `failed_events`
    - _Requirements: 1.3, 1.5, 2.4, 2.5, 2.6, 3.3, 3.4, 3.5, 3.7, 3.8, 4.1, 4.2, 4.4, 4.5, 4.7, 4.8, 5.3, 5.4, 5.5_

- [~] 4. Checkpoint - Domain, infrastructure, and application logic
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 5. Implement REST interface layer
  - [~] 5.1 Implement REST routes and error mapping
    - Create `src/url_shortener/interface/routes.py` exposing a FastAPI router
    - `POST /links` → `CreateLinkHandler`, returns 201 `{short_code, url}`
    - `POST /links/{short_code}/deactivate` → `DeactivateLinkHandler`, returns 200 `{short_code, status, deactivated_at}`
    - `GET /{short_code}` → `ResolveShortCodeHandler`, returns 302 with `Location` header
    - `GET /links/{short_code}/analytics` → `GetAnalyticsHandler`, returns 200 analytics payload
    - Map domain/application exceptions to HTTP status codes (400/404/409/410/413/500/503 etc.) using a single error envelope `{error, message}`
    - Enforce 8 KB body cap on `POST /links` only after URL format validation passes (413)
    - _Requirements: 1.2, 1.5, 1.6, 2.3, 2.4, 2.5, 2.6, 3.1, 3.4, 3.5, 3.7, 3.8, 5.1, 5.3, 5.5, 5.6, 8.1, 8.2, 8.3, 8.4_

  - [~] 5.2 Implement HTTP-protocol concerns (content-type, JSON parsing, 404/405)
    - Reject command/analytics requests whose `Content-Type` is missing or not `application/json` with HTTP 415
    - Return HTTP 400 when a body declared as JSON cannot be parsed
    - Customize FastAPI exception handlers so undefined endpoints return 404 with the JSON error envelope and unsupported methods return 405 with the JSON error envelope
    - Set `Content-Type: application/json` on all non-redirect responses
    - _Requirements: 8.2, 8.3, 8.5, 8.6, 8.7, 8.8_

  - [~] 5.3 Implement startup sequence and 503-on-failure mode
    - Create `src/url_shortener/interface/startup.py` (or extend `app.py`) to open Write_DB and Read_DB connections and run `ensure_schema()` on each within a 30-second budget per database
    - On any startup failure (connection, schema mismatch, corrupt file) log the file path and reason and refuse to bind / accept REST traffic
    - When configured for the post-startup degraded mode (commit failures), respond 503 to all requests with the JSON error envelope
    - _Requirements: 6.7, 6.8, 7.3, 7.4, 7.5, 7.6_

  - [~] 5.4 Write unit tests for REST routes and protocol behavior
    - Status-code mapping for each handler exception (400/404/409/410/413/415/500/503)
    - Content-Type 415, JSON-parse 400, undefined endpoint 404, unsupported method 405
    - 8 KB payload boundary on `POST /links` evaluated after URL validation
    - _Requirements: 1.5, 1.6, 8.2, 8.5, 8.6, 8.7, 8.8_

- [ ] 6. Compose application and integrate end-to-end
  - [~] 6.1 Wire components together in the application entry point
    - Create `src/url_shortener/app.py` (or `main.py`) that instantiates `Clock`, `ShortCodeGenerator`, `EventBus`, `WriteRepository`, `ReadRepository`, all four handlers, the `Projector`, and the FastAPI app
    - Start the projector as an `asyncio` background task on app startup; cancel it cleanly on shutdown
    - Expose `/metrics/projection-lag` (or equivalent) reading from the projector’s in-memory diagnostic
    - Read `WRITE_DB_PATH` and `READ_DB_PATH` from environment / config so the two SQLite files have non-identical absolute paths
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5, 6.6, 9.5_

  - [~] 6.2 Write integration tests for the full CQRS flow
    - Use `httpx.AsyncClient` against the FastAPI app with temporary SQLite files
    - End-to-end create → resolve (302) → analytics (count = 1) with a polling wait bounded by the 5s eventual-consistency budget
    - Deactivate flow: deactivate → resolve returns 410 → analytics still shows historical data (preserves `created_at`, `long_url`, click_count)
    - Click projection idempotency: replay the same `LinkClicked` event twice and verify count increments only once
    - Error flows: 400 invalid format, 404 unknown code, 409 already inactive, 410 inactive on resolve, 415/400 content-type/parse errors
    - _Requirements: 1.1, 1.2, 1.4, 2.1, 2.3, 2.4, 2.5, 2.7, 3.1, 3.2, 3.4, 3.5, 4.1, 4.6, 4.8, 5.1, 5.3, 5.4, 8.5, 8.6, 8.7, 8.8, 9.1, 9.2, 9.6_

  - [~] 6.3 Write integration test for persistence across restarts
    - Create links and click them, shut down the app, reopen it pointing to the same SQLite files
    - Verify all links, statuses, creation timestamps, and click counts survive
    - Verify behaviour when one of the DB files is missing at startup (auto-create + schema init)
    - Verify behaviour when a DB file exists but has an incompatible schema (refuse traffic, all requests return 503)
    - _Requirements: 7.1, 7.2, 7.3, 7.4, 7.5, 7.6_

- [~] 7. Final checkpoint - Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for a faster MVP, but are recommended for confidence in the CQRS, idempotency, and persistence guarantees.
- Each task references the specific acceptance criteria it implements for traceability back to `requirements.md`.
- The design does not define a Correctness Properties section, so this plan uses unit and integration tests rather than property-based tests.
- Checkpoints (tasks 4 and 7) are explicit pause points to confirm the layered slice is healthy before moving on.
- Implementation language: Python 3.11+, FastAPI, aiosqlite, pytest, pytest-asyncio, httpx (per the design).

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2", "1.3"] },
    { "id": 2, "tasks": ["1.4", "2.1", "2.3", "2.4"] },
    { "id": 3, "tasks": ["1.5", "2.2"] },
    { "id": 4, "tasks": ["2.5", "3.1", "3.2", "3.3", "3.4", "3.5"] },
    { "id": 5, "tasks": ["3.6", "5.1", "5.3"] },
    { "id": 6, "tasks": ["5.2"] },
    { "id": 7, "tasks": ["5.4", "6.1"] },
    { "id": 8, "tasks": ["6.2", "6.3"] }
  ]
}
```
