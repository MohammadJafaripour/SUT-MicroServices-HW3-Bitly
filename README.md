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