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
