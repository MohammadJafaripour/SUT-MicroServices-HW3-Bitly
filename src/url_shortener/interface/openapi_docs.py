"""OpenAPI / Swagger metadata for the URL Shortener REST API.

The route decorators in :mod:`url_shortener.interface.routes` consume the
``*_DOCS`` dicts defined here via ``**`` unpacking. Keeping the metadata
in a dedicated module means that:

* ``routes.py`` stays focused on request parsing and status-code mapping.
* The Swagger surface can be reviewed and edited in one place.
* Examples can be reused across endpoints (for instance, the
  ``ErrorEnvelope`` examples for invalid short codes).

All response examples mirror the actual envelopes produced by
:mod:`url_shortener.interface.routes` and
:mod:`url_shortener.interface.middleware`, so what users see in Swagger
matches the live API exactly.

Tags
----

* ``Commands`` -- write-side endpoints (``POST /links``,
  ``POST /links/{short_code}/deactivate``).
* ``Queries`` -- read-side endpoints (``GET /{short_code}``,
  ``GET /links/{short_code}/analytics``).
* ``Operator`` -- diagnostic surfaces intended for operators
  (``GET /metrics/projection-lag``).
"""

from __future__ import annotations

from typing import Any

from .schemas import (
    AnalyticsResponse,
    CreateLinkResponse,
    DeactivateLinkResponse,
    ErrorEnvelope,
    ProjectionLagResponse,
)

__all__ = [
    "TAGS_METADATA",
    "API_DESCRIPTION",
    "CREATE_LINK_DOCS",
    "DEACTIVATE_LINK_DOCS",
    "RESOLVE_SHORT_CODE_DOCS",
    "GET_ANALYTICS_DOCS",
    "PROJECTION_LAG_DOCS",
]


# ---------------------------------------------------------------------------
# App-level metadata
# ---------------------------------------------------------------------------


TAGS_METADATA: list[dict[str, Any]] = [
    {
        "name": "Commands",
        "description": (
            "Write-side endpoints. These mutate authoritative state in "
            "**write.db** and emit domain events that the projector "
            "consumes asynchronously to update **read.db**."
        ),
    },
    {
        "name": "Queries",
        "description": (
            "Read-side endpoints. These read exclusively from **read.db** "
            "for sub-millisecond redirects and analytics lookups. Eventual "
            "consistency budget: 5 s at the 95th percentile."
        ),
    },
    {
        "name": "Operator",
        "description": (
            "Operator-facing diagnostics. Not intended for end users."
        ),
    },
]


API_DESCRIPTION: str = """
A Bitly-style URL shortener built with **Clean Architecture** and **CQRS**.

## How to test from this page

1. Expand any endpoint below.
2. Click **Try it out**.
3. Edit the example payload (or use it as-is).
4. Click **Execute**.

The Swagger UI runs against this same FastAPI process, so a `POST /links`
call here creates a real link in `write.db`, the projector updates
`read.db`, and a subsequent `GET /links/{short_code}/analytics` will
reflect any clicks you record via `GET /{short_code}`.

## Endpoints at a glance

| Method | Path                                  | Purpose                              |
| ------ | ------------------------------------- | ------------------------------------ |
| POST   | `/links`                              | Create a new short link              |
| POST   | `/links/{short_code}/deactivate`      | Deactivate an existing short link    |
| GET    | `/{short_code}`                       | Redirect to the original URL (302)   |
| GET    | `/links/{short_code}/analytics`       | View click analytics for a short link|
| GET    | `/metrics/projection-lag`             | Operator diagnostic for the projector|

## Error envelope

Every 4xx / 5xx response uses a single JSON shape:

```json
{ "error": "InvalidShortCode", "message": "short_code length must be ..." }
```

`error` is a stable, machine-readable code; `message` is human-readable.

## Useful tips

* Short codes are **7-10 characters** from `[A-Za-z0-9]`. Anything outside
  that range returns **400 InvalidShortCode** before any database lookup.
* Long URLs must use **http** or **https** with a non-empty host and be
  at most **2048** characters.
* Click analytics are **eventually consistent**: a click recorded by
  `GET /{short_code}` typically appears in `GET /links/.../analytics`
  within a few hundred milliseconds.
"""


# ---------------------------------------------------------------------------
# Reusable error responses
# ---------------------------------------------------------------------------


_INVALID_SHORT_CODE_RESPONSE: dict[str, Any] = {
    "model": ErrorEnvelope,
    "description": (
        "The `short_code` does not match the format invariant "
        "(7-10 characters from `[A-Za-z0-9]`). No database lookup is "
        "performed for an invalid short code."
    ),
    "content": {
        "application/json": {
            "examples": {
                "too_short": {
                    "summary": "Short code is too short",
                    "value": {
                        "error": "InvalidShortCode",
                        "message": (
                            "short_code length must be between 7 and 10 "
                            "characters, got 4"
                        ),
                    },
                },
                "bad_alphabet": {
                    "summary": "Short code contains invalid characters",
                    "value": {
                        "error": "InvalidShortCode",
                        "message": (
                            "short_code must contain only characters "
                            "from [A-Za-z0-9]"
                        ),
                    },
                },
            }
        }
    },
}


_LINK_NOT_FOUND_RESPONSE: dict[str, Any] = {
    "model": ErrorEnvelope,
    "description": "No link exists for the supplied `short_code`.",
    "content": {
        "application/json": {
            "example": {
                "error": "LinkNotFound",
                "message": "link 'Ab3xY9z' was not found",
            }
        }
    },
}


_READ_DB_UNAVAILABLE_RESPONSE: dict[str, Any] = {
    "model": ErrorEnvelope,
    "description": (
        "The Read_DB is unreachable or the lookup exceeded the 1-second "
        "statement budget."
    ),
    "content": {
        "application/json": {
            "example": {
                "error": "ServiceUnavailable",
                "message": (
                    "Read_DB query exceeded the 1-second timeout"
                ),
            }
        }
    },
}


_UNSUPPORTED_MEDIA_TYPE_RESPONSE: dict[str, Any] = {
    "model": ErrorEnvelope,
    "description": (
        "The request includes a body but the `Content-Type` header is "
        "missing or is not `application/json`."
    ),
    "content": {
        "application/json": {
            "example": {
                "error": "UnsupportedMediaType",
                "message": (
                    "Content-Type header is required and must be "
                    "'application/json'."
                ),
            }
        }
    },
}


# ---------------------------------------------------------------------------
# Per-endpoint documentation
# ---------------------------------------------------------------------------


CREATE_LINK_DOCS: dict[str, Any] = {
    "summary": "Create a short link",
    "description": (
        "Persist a new active link in `write.db` and return its short "
        "code together with the full short URL.\n\n"
        "**Validation order** (per Requirement 1.5/1.6): the `long_url` "
        "is validated against the URL invariants first; only after the "
        "URL passes is the request body checked against the 8 KB size "
        "cap. A malformed URL therefore returns **400** even when the "
        "body is also oversized.\n\n"
        "**Try it**: paste any `https://...` URL into `long_url` and "
        "click **Execute**. On success you'll get a `short_code` you "
        "can use with the redirect and analytics endpoints below."
    ),
    "tags": ["Commands"],
    "responses": {
        201: {
            "model": CreateLinkResponse,
            "description": "Link created successfully.",
        },
        400: {
            "model": ErrorEnvelope,
            "description": (
                "The `long_url` is missing, malformed, or the request "
                "body could not be parsed as JSON."
            ),
            "content": {
                "application/json": {
                    "examples": {
                        "missing_scheme": {
                            "summary": "URL is missing http/https scheme",
                            "value": {
                                "error": "InvalidLongURL",
                                "message": (
                                    "long_url must use one of the schemes "
                                    "[http, https], got 'ftp'"
                                ),
                            },
                        },
                        "empty": {
                            "summary": "long_url is empty",
                            "value": {
                                "error": "InvalidLongURL",
                                "message": "long_url must not be empty",
                            },
                        },
                        "missing_host": {
                            "summary": "URL has no host",
                            "value": {
                                "error": "InvalidLongURL",
                                "message": (
                                    "long_url must contain a non-empty host"
                                ),
                            },
                        },
                        "bad_json": {
                            "summary": "Body is not valid JSON",
                            "value": {
                                "error": "InvalidJSON",
                                "message": (
                                    "Request body could not be parsed as "
                                    "JSON: Expecting value"
                                ),
                            },
                        },
                    }
                }
            },
        },
        413: {
            "model": ErrorEnvelope,
            "description": (
                "The request body exceeds the 8 KB cap. This check runs "
                "**after** URL validation, so a malformed URL still "
                "returns 400."
            ),
            "content": {
                "application/json": {
                    "example": {
                        "error": "PayloadTooLarge",
                        "message": "Request body exceeds 8192 bytes.",
                    }
                }
            },
        },
        415: _UNSUPPORTED_MEDIA_TYPE_RESPONSE,
        500: {
            "model": ErrorEnvelope,
            "description": (
                "Short-code generation could not produce a unique value "
                "within 5 attempts (Requirement 1.3)."
            ),
            "content": {
                "application/json": {
                    "example": {
                        "error": "ShortCodeGenerationError",
                        "message": (
                            "failed to generate a unique short_code after "
                            "5 attempts"
                        ),
                    }
                }
            },
        },
    },
    "openapi_extra": {
        "requestBody": {
            "required": True,
            "description": "JSON object containing the long URL to shorten.",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["long_url"],
                        "properties": {
                            "long_url": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 2048,
                                "description": (
                                    "Destination URL. http or https only, "
                                    "non-empty host, max 2048 chars."
                                ),
                                "example": (
                                    "https://example.com/very/long/path/"
                                    "to/article?id=42"
                                ),
                            }
                        },
                    },
                    "examples": {
                        "typical": {
                            "summary": "A typical long URL",
                            "value": {
                                "long_url": (
                                    "https://example.com/very/long/path/"
                                    "to/article?id=42"
                                )
                            },
                        },
                        "with_query": {
                            "summary": "URL with query parameters",
                            "value": {
                                "long_url": (
                                    "https://example.com/search?"
                                    "q=clean+architecture&page=2"
                                )
                            },
                        },
                        "http": {
                            "summary": "Plain http URL",
                            "value": {
                                "long_url": "http://example.org/about"
                            },
                        },
                    },
                }
            },
        }
    },
}


DEACTIVATE_LINK_DOCS: dict[str, Any] = {
    "summary": "Deactivate a short link",
    "description": (
        "Mark an existing short link as inactive. After this call, "
        "`GET /{short_code}` returns **410 Gone** and analytics queries "
        "still return the historical click data with the new status. "
        "The link's `created_at`, `long_url`, and click counters are "
        "preserved (Requirement 2.7).\n\n"
        "**Try it**: first create a link via `POST /links`, then paste "
        "the returned `short_code` into the path parameter and click "
        "**Execute**. The body is empty for this endpoint."
    ),
    "tags": ["Commands"],
    "responses": {
        200: {
            "model": DeactivateLinkResponse,
            "description": "Link successfully deactivated.",
        },
        400: _INVALID_SHORT_CODE_RESPONSE,
        404: _LINK_NOT_FOUND_RESPONSE,
        409: {
            "model": ErrorEnvelope,
            "description": "The link is already inactive.",
            "content": {
                "application/json": {
                    "example": {
                        "error": "LinkAlreadyInactive",
                        "message": "link 'Ab3xY9z' is already inactive",
                    }
                }
            },
        },
    },
}


RESOLVE_SHORT_CODE_DOCS: dict[str, Any] = {
    "summary": "Redirect to the original URL",
    "description": (
        "Resolve a short code from `read.db` and return an HTTP **302** "
        "redirect with the original URL in the `Location` header. Each "
        "successful redirect publishes a `LinkClicked` domain event to "
        "the in-process bus; the projector consumes it and increments "
        "the click counter and `last_clicked_at` in `read.db`. Click "
        "events are recorded **even if** the in-process publish fails "
        "(Requirement 3.3); the user always gets their redirect.\n\n"
        "## ⚠️ About \"Try it out\" in Swagger UI\n\n"
        "Clicking **Execute** here will almost always show "
        "`TypeError: NetworkError when attempting to fetch resource` "
        "or `Code: Undocumented`. **This is expected** and **the "
        "endpoint is working correctly** — it is a Swagger UI "
        "limitation, not an API bug.\n\n"
        "**Why it happens.** Swagger UI uses the browser's `fetch()` "
        "API, which automatically follows redirects. When the server "
        "responds with `302 Location: https://example.com/...`, the "
        "browser tries to fetch that external URL from the Swagger UI "
        "page. The cross-origin site does not return CORS headers for "
        "`localhost:8000`, so the browser aborts the request and "
        "Swagger UI cannot read either response.\n\n"
        "**Important:** even though Swagger UI shows an error, the "
        "redirect *did* succeed on the server, the `LinkClicked` event "
        "*was* published, and the projector *did* increment the "
        "analytics counter. Open `GET /links/{short_code}/analytics` "
        "after \"failing\" here and you will see `click_count` go up.\n\n"
        "## How to test this endpoint properly\n\n"
        "1. **Open the short URL directly in a new browser tab**: "
        "navigate to `http://localhost:8000/<your-short-code>`. The "
        "browser will follow the redirect natively and you will land "
        "on the long URL.\n"
        "2. **Use `curl -i`** to see the raw response headers:\n"
        "   ```bash\n"
        "   curl -i http://localhost:8000/<your-short-code>\n"
        "   ```\n"
        "   You will see `HTTP/1.1 302 Found` and the `Location` header.\n"
        "3. **Use `curl -I` (HEAD)** for an even shorter view:\n"
        "   ```bash\n"
        "   curl -I http://localhost:8000/<your-short-code>\n"
        "   ```\n"
        "4. **Verify the click was recorded** by calling "
        "`GET /links/{short_code}/analytics` in this Swagger UI right "
        "after — `click_count` should reflect the redirect.\n\n"
        "## What Swagger UI *can* still show you here\n\n"
        "* The 4xx error envelopes (400 / 404 / 410): trying a malformed "
        "code, a non-existent code, or a deactivated code returns JSON "
        "and Swagger UI displays it normally.\n"
        "* The 503 envelope when the Read_DB is unavailable.\n"
    ),
    "tags": ["Queries"],
    "responses": {
        302: {
            "description": (
                "Redirect to the original URL. The `Location` header "
                "contains the full long URL."
            ),
            "content": {
                "text/html": {
                    "example": (
                        "<!-- empty body; see Location header -->"
                    )
                }
            },
            "headers": {
                "Location": {
                    "description": (
                        "Full long URL the user is being redirected to."
                    ),
                    "schema": {
                        "type": "string",
                        "example": (
                            "https://example.com/very/long/path/to/article"
                        ),
                    },
                }
            },
        },
        400: _INVALID_SHORT_CODE_RESPONSE,
        404: _LINK_NOT_FOUND_RESPONSE,
        410: {
            "model": ErrorEnvelope,
            "description": "The link exists but has been deactivated.",
            "content": {
                "application/json": {
                    "example": {
                        "error": "LinkInactive",
                        "message": (
                            "link is inactive for short_code='Ab3xY9z'"
                        ),
                    }
                }
            },
        },
        503: _READ_DB_UNAVAILABLE_RESPONSE,
    },
}


GET_ANALYTICS_DOCS: dict[str, Any] = {
    "summary": "View click analytics for a short link",
    "description": (
        "Return analytics for the given short code, sourced exclusively "
        "from `read.db`. A link with no recorded clicks comes back with "
        "`click_count = 0` and `last_clicked_at = null`.\n\n"
        "Click counters are **eventually consistent** with respect to "
        "redirect activity. After a `GET /{short_code}` succeeds, the "
        "click usually appears here within a few hundred milliseconds; "
        "the design budget is 5 seconds at the 95th percentile."
    ),
    "tags": ["Queries"],
    "responses": {
        200: {
            "model": AnalyticsResponse,
            "description": "Analytics retrieved successfully.",
            "content": {
                "application/json": {
                    "examples": {
                        "with_clicks": {
                            "summary": "Active link with recorded clicks",
                            "value": {
                                "short_code": "Ab3xY9z",
                                "long_url": (
                                    "https://example.com/very/long/path"
                                ),
                                "status": "active",
                                "click_count": 42,
                                "last_clicked_at": (
                                    "2026-06-19T12:34:56.000000Z"
                                ),
                            },
                        },
                        "never_clicked": {
                            "summary": "Active link with no clicks yet",
                            "value": {
                                "short_code": "Ab3xY9z",
                                "long_url": (
                                    "https://example.com/very/long/path"
                                ),
                                "status": "active",
                                "click_count": 0,
                                "last_clicked_at": None,
                            },
                        },
                        "deactivated": {
                            "summary": "Deactivated link with historical data",
                            "value": {
                                "short_code": "Ab3xY9z",
                                "long_url": (
                                    "https://example.com/very/long/path"
                                ),
                                "status": "inactive",
                                "click_count": 42,
                                "last_clicked_at": (
                                    "2026-06-19T12:34:56.000000Z"
                                ),
                            },
                        },
                    }
                }
            },
        },
        400: _INVALID_SHORT_CODE_RESPONSE,
        404: _LINK_NOT_FOUND_RESPONSE,
        503: _READ_DB_UNAVAILABLE_RESPONSE,
    },
}


PROJECTION_LAG_DOCS: dict[str, Any] = {
    "summary": "Projector diagnostic snapshot",
    "description": (
        "Return the projector's in-memory diagnostic state: how many "
        "events have been applied, how many failed all retries, the "
        "publish-to-apply latency of the latest event, and the maximum "
        "latency observed since process boot. Counters reset on restart.\n\n"
        "Intended for operators investigating eventual-consistency lag "
        "or terminally failed events. The `failed_events` list is a "
        "bounded ring buffer (cap 100)."
    ),
    "tags": ["Operator"],
    "responses": {
        200: {
            "model": ProjectionLagResponse,
            "description": "Diagnostic snapshot.",
        },
        503: {
            "model": ErrorEnvelope,
            "description": (
                "Projector is not yet initialized (the application "
                "lifespan has not finished booting)."
            ),
            "content": {
                "application/json": {
                    "example": {
                        "error": "ServiceUnavailable",
                        "message": "Projector is not initialized.",
                    }
                }
            },
        },
    },
}
