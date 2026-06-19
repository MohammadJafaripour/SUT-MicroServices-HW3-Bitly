# URL Shortener and Analytics

A Bitly-style URL shortener built with Clean Architecture and CQRS.

- Write side: `POST /links`, `POST /links/{short_code}/deactivate`
- Read side: `GET /{short_code}` (302 redirect), `GET /links/{short_code}/analytics`
- Two SQLite files (`write.db`, `read.db`) keep authoritative state and read-optimized
  views separate; an in-process event bus drives a Projector that updates the Read DB.

## Layout

```
src/url_shortener/
    domain/           # aggregates, value objects, events (no I/O)
    application/      # use-case handlers and the Projector
    infrastructure/   # SQLite repositories, event bus, clock, id generation
    interface/        # FastAPI routes, error mapping, startup
tests/
    unit/
    integration/
```


## Setup

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```


## Running tests

```powershell
pytest
```


## Running the API & Swagger UI

```powershell
uvicorn url_shortener.app:create_app --factory --reload
```

Once the server is running, visit:

| URL                           | What you get                                          |
| ----------------------------- | ----------------------------------------------------- |
| http://localhost:8000/docs    | **Swagger UI** with "Try it out" for every endpoint   |
| http://localhost:8000/redoc   | ReDoc rendering of the same OpenAPI spec              |
| http://localhost:8000/openapi.json | Raw OpenAPI 3.x JSON                              |

Optional environment variables:

| Variable          | Default                  | Purpose                              |
| ----------------- | ------------------------ | ------------------------------------ |
| `WRITE_DB_PATH`   | `./write.db`             | Path to the Write_DB SQLite file     |
| `READ_DB_PATH`    | `./read.db`              | Path to the Read_DB SQLite file      |
| `BASE_URL`        | `https://short.example`  | Public host used in `POST /links` responses |

## Endpoints

The API has five endpoints, organized into three Swagger tags:

### Commands (write side, mutate `write.db`)

#### `POST /links` — Create a short link

Create a new active link.

```bash
curl -X POST http://localhost:8000/links \
  -H "Content-Type: application/json" \
  -d '{"long_url": "https://example.com/very/long/path/to/article?id=42"}'
```

Response **201**:

```json
{ "short_code": "Ab3xY9z", "url": "https://short.example/Ab3xY9z" }
```

Common error responses:

| Status | When                                                    |
| ------ | ------------------------------------------------------- |
| 400    | `long_url` missing, malformed, or wrong scheme; bad JSON |
| 413    | Body exceeds 8 KB after URL passes validation           |
| 415    | `Content-Type` is missing or not `application/json`     |
| 500    | Could not generate a unique short code in 5 attempts    |

#### `POST /links/{short_code}/deactivate` — Deactivate a link

```bash
curl -X POST http://localhost:8000/links/Ab3xY9z/deactivate
```

Response **200**:

```json
{
  "short_code": "Ab3xY9z",
  "status": "inactive",
  "deactivated_at": "2026-06-19T12:34:56.000000Z"
}
```

| Status | When                                          |
| ------ | --------------------------------------------- |
| 400    | `short_code` does not match the format        |
| 404    | No link exists for that short code            |
| 409    | Link is already inactive                      |

### Queries (read side, read from `read.db`)

#### `GET /{short_code}` — Redirect

```bash
curl -i http://localhost:8000/Ab3xY9z
```

Response **302** with `Location: <long_url>`. Each successful redirect publishes a `LinkClicked` event that the projector applies to `read.db` asynchronously.

| Status | When                                          |
| ------ | --------------------------------------------- |
| 400    | `short_code` does not match the format        |
| 404    | No link exists for that short code            |
| 410    | Link exists but has been deactivated          |
| 503    | Read_DB unreachable or read exceeded 1 second |

#### `GET /links/{short_code}/analytics` — View analytics

```bash
curl http://localhost:8000/links/Ab3xY9z/analytics
```

Response **200**:

```json
{
  "short_code": "Ab3xY9z",
  "long_url": "https://example.com/very/long/path",
  "status": "active",
  "click_count": 42,
  "last_clicked_at": "2026-06-19T12:34:56.000000Z"
}
```

A link with no recorded clicks comes back with `click_count: 0` and `last_clicked_at: null`. Click projection is eventually consistent (≤5 s at the 95th percentile).

### Operator

#### `GET /metrics/projection-lag` — Projector diagnostic

```bash
curl http://localhost:8000/metrics/projection-lag
```

Response **200**:

```json
{
  "applied_count": 1234,
  "failed_count": 0,
  "latest_lag_ms": 47.3,
  "max_lag_ms": 152.8,
  "failed_events": []
}
```

## End-to-end test from Swagger UI

A quick scenario you can run mostly from `/docs`:

1. **Create** — `POST /links` → click *Try it out* → use the `typical` example → **Execute**. Copy the returned `short_code`.
2. **Redirect** — *do this in a new browser tab*, not from Swagger UI: open `http://localhost:8000/<short_code>` directly. You'll be redirected to the long URL. (Swagger UI's "Try it out" cannot test this endpoint — see note below.)
3. **Analytics** — back in Swagger UI: `GET /links/{short_code}/analytics` → paste the code → **Execute**. You should see `click_count: 1` (give the projector a moment if it shows 0; refresh).
4. **Deactivate** — `POST /links/{short_code}/deactivate` → paste the code → **Execute**.
5. **Verify deactivation** — open `http://localhost:8000/<short_code>` in the browser tab again → you'll see the **410** JSON error. Analytics still show the historical click count and original `long_url`.

### Why Swagger UI can't test the redirect endpoint

Swagger UI's "Try it out" uses the browser's `fetch()` API, which automatically follows redirects. When `GET /{short_code}` returns `302 Location: https://example.com/...`, the browser tries to fetch that external URL from the Swagger UI page (`localhost:8000`). The destination doesn't return CORS headers for your local origin, so the browser aborts and Swagger UI displays `TypeError: NetworkError when attempting to fetch resource` (often shown as `Code: Undocumented`). **This is expected behavior, not a bug** — the redirect succeeded, the `LinkClicked` event was published, and analytics were incremented; only Swagger UI's display failed.

To test the redirect, use any of these instead:

```powershell
# See the 302 and Location header
curl -i http://localhost:8000/<short_code>

# Or just HEAD
curl -I http://localhost:8000/<short_code>

# Or open it in a real browser tab — the browser handles 302s natively
start http://localhost:8000/<short_code>
```



## Architecture

The system follows Clean Architecture (dependencies point inward: Infrastructure → Interface Adapters → Application → Entities) and CQRS (the Application layer is split into Commands writing to `write.db` and Queries reading from `read.db`, bridged by an in-process Event Bus and a Projector).

```mermaid
flowchart TB
    Client(["REST Client"])

    subgraph INFRA["🔌 Infrastructure — Frameworks &amp; Drivers"]
        direction TB
        Router["FastAPI Router<br/>HTTP / JSON"]
        WriteDB[("Write DB<br/><b>write.db</b><br/>SQLite · WAL")]
        ReadDB[("Read DB<br/><b>read.db</b><br/>SQLite · WAL")]
        Bus{{"Internal Event Bus<br/>asyncio.Queue"}}
    end

    subgraph ADAPTERS["🔄 Interface Adapters"]
        direction TB
        Routes["Route Handlers<br/>DTO ↔ HTTP, error mapping"]
        WriteRepo["WriteRepository<br/>SQLite adapter"]
        ReadRepo["ReadRepository<br/>SQLite adapter"]
        BusAdapter["EventBus Adapter<br/>publish / subscribe"]
    end

    subgraph APP["⚙️ Application — Use Cases"]
        direction TB
        subgraph CMD["✏️ Commands (Write Side)"]
            CreateLink["CreateLinkHandler"]
            DeactivateLink["DeactivateLinkHandler"]
        end
        subgraph QRY["🔍 Queries (Read Side)"]
            Redirect["ResolveShortCodeHandler<br/>(RedirectLink)"]
            Analytics["GetAnalyticsHandler"]
        end
        Projector["📥 Projector<br/>Event Consumer"]
    end

    subgraph DOMAIN["💎 Entities — Domain"]
        direction TB
        Link["Link Aggregate"]
        VO["Value Objects<br/>ShortCode · LongURL · LinkStatus"]
        Events["Domain Events<br/>LinkCreated · LinkDeactivated · LinkClicked"]
    end

    %% Inbound HTTP
    Client -->|HTTP request| Router
    Router --> Routes

    %% Route dispatch into use cases
    Routes -->|POST /links| CreateLink
    Routes -->|POST /links/:code/deactivate| DeactivateLink
    Routes -->|GET /:code| Redirect
    Routes -->|GET /links/:code/analytics| Analytics

    %% Commands operate on the domain and persist to Write DB
    CreateLink --> Link
    DeactivateLink --> Link
    Link --> VO
    Link -.->|emits| Events

    CreateLink -->|insert link| WriteRepo
    DeactivateLink -->|update status| WriteRepo
    WriteRepo --> WriteDB

    %% Commands publish domain events
    CreateLink -->|publish LinkCreated| BusAdapter
    DeactivateLink -->|publish LinkDeactivated| BusAdapter

    %% Queries read only from Read DB
    Redirect -->|find link_view| ReadRepo
    Analytics -->|find link_view + analytics| ReadRepo
    ReadRepo --> ReadDB

    %% Redirect emits LinkClicked into the bus
    Redirect -->|publish LinkClicked| BusAdapter

    %% Event pipeline
    BusAdapter --> Bus
    Bus --> Projector

    %% Projector updates the Read DB (the only writer to read.db)
    Projector -->|upsert link_view<br/>increment click<br/>set status| ReadRepo

    %% Styling
    classDef infra fill:#1e293b,stroke:#64748b,stroke-width:1px,color:#e2e8f0
    classDef adapter fill:#0f766e,stroke:#14b8a6,stroke-width:1px,color:#ecfeff
    classDef cmd fill:#7c2d12,stroke:#ea580c,stroke-width:1px,color:#fff7ed
    classDef qry fill:#1e3a8a,stroke:#3b82f6,stroke-width:1px,color:#eff6ff
    classDef proj fill:#6b21a8,stroke:#a855f7,stroke-width:1px,color:#faf5ff
    classDef domain fill:#854d0e,stroke:#eab308,stroke-width:1px,color:#fefce8
    classDef client fill:#374151,stroke:#9ca3af,stroke-width:1px,color:#f9fafb

    class Router,WriteDB,ReadDB,Bus infra
    class Routes,WriteRepo,ReadRepo,BusAdapter adapter
    class CreateLink,DeactivateLink cmd
    class Redirect,Analytics qry
    class Projector proj
    class Link,VO,Events domain
    class Client client
```

**How to read it**

- The four subgraphs are the Clean Architecture layers; arrows always cross inward (frameworks depend on adapters, adapters depend on use cases, use cases depend on entities).
- The Application layer is split into **Commands** (write to `write.db`) and **Queries** (read from `read.db`). Neither side touches the other database directly.
- The **Event Bus** is the only bridge between sides. `RedirectLink` publishes `LinkClicked`; the **Projector** consumes it and updates `read.db`, giving the system its eventual-consistency property.
- The Projector is the only component that writes to `read.db`, preserving the CQRS boundary defined in Requirement 6.


