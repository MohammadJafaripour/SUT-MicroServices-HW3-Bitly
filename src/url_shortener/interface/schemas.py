"""Pydantic schemas used to document the REST API in OpenAPI / Swagger.

The route handlers in :mod:`url_shortener.interface.routes` parse and
validate requests themselves and return :class:`fastapi.responses.JSONResponse`
so they keep full control over the error envelope and over the validation
ordering required by Requirements 1.5 / 1.6. These schemas are therefore
documentation-only: declaring them in ``responses=`` on each route makes
them appear in the Swagger UI without forcing FastAPI to take over
parsing or serialization of the actual responses.

Each model carries an ``example`` so the rendered Swagger page is
immediately useful for "Try it out".
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ErrorEnvelope",
    "CreateLinkRequest",
    "CreateLinkResponse",
    "DeactivateLinkResponse",
    "AnalyticsResponse",
    "FailedEventEntry",
    "ProjectionLagResponse",
]


class ErrorEnvelope(BaseModel):
    """Standard JSON error envelope returned by every 4xx / 5xx response."""

    error: str = Field(..., description="Stable, machine-readable error code.")
    message: str = Field(..., description="Human-readable explanation.")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "error": "InvalidShortCode",
                "message": (
                    "short_code length must be between 7 and 10 characters, "
                    "got 4"
                ),
            }
        }
    )


class CreateLinkRequest(BaseModel):
    """Request body for ``POST /links``."""

    long_url: str = Field(
        ...,
        min_length=1,
        max_length=2048,
        description=(
            "Destination URL. Must use the http or https scheme and "
            "contain a non-empty host. Length is bounded to 2048 chars."
        ),
        examples=["https://example.com/very/long/path/to/article?id=42"],
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "long_url": "https://example.com/very/long/path/to/article?id=42"
            }
        }
    )


class CreateLinkResponse(BaseModel):
    """Response body for a successful ``POST /links`` (HTTP 201)."""

    short_code: str = Field(
        ...,
        description="The 7-10 character identifier assigned to the new link.",
    )
    url: str = Field(
        ..., description="The full short URL ready to share."
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "short_code": "Ab3xY9z",
                "url": "https://short.example/Ab3xY9z",
            }
        }
    )


class DeactivateLinkResponse(BaseModel):
    """Response body for a successful ``POST /links/{short_code}/deactivate``."""

    short_code: str
    status: Literal["inactive"] = Field(
        ..., description="Always 'inactive' for this endpoint."
    )
    deactivated_at: str = Field(
        ...,
        description="UTC ISO-8601 timestamp at which the link was deactivated.",
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "short_code": "Ab3xY9z",
                "status": "inactive",
                "deactivated_at": "2026-06-19T12:34:56.000000Z",
            }
        }
    )


class AnalyticsResponse(BaseModel):
    """Response body for ``GET /links/{short_code}/analytics`` (HTTP 200)."""

    short_code: str
    long_url: str
    status: Literal["active", "inactive"]
    click_count: int = Field(
        ..., ge=0, description="Number of clicks projected onto the Read_DB."
    )
    last_clicked_at: Optional[str] = Field(
        None,
        description=(
            "UTC ISO-8601 timestamp of the most recently projected click, "
            "or null if the link has never been clicked."
        ),
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "short_code": "Ab3xY9z",
                "long_url": "https://example.com/very/long/path/to/article",
                "status": "active",
                "click_count": 42,
                "last_clicked_at": "2026-06-19T12:34:56.000000Z",
            }
        }
    )


class FailedEventEntry(BaseModel):
    """One terminally failed projection event in the operator diagnostic feed."""

    event_id: Optional[str] = Field(
        None, description="Unique event identifier (UUID4 string) or null."
    )
    event_type: str = Field(
        ...,
        description="Domain event class name (LinkCreated / LinkDeactivated / LinkClicked).",
    )
    short_code: str
    occurred_at: Optional[str] = Field(
        None, description="UTC ISO-8601 timestamp the event represents."
    )
    failed_at: Optional[str] = Field(
        None,
        description="UTC ISO-8601 timestamp at which the projector gave up.",
    )
    reason: str = Field(..., description="Failure reason recorded by the projector.")


class ProjectionLagResponse(BaseModel):
    """Response body for ``GET /metrics/projection-lag``.

    All counters reset on process restart. ``failed_events`` is a
    bounded ring buffer of the most recent terminally failed events so
    operators can inspect them without unbounded memory growth.
    """

    applied_count: int = Field(
        ..., ge=0, description="Total number of events successfully applied."
    )
    failed_count: int = Field(
        ..., ge=0, description="Total number of events that failed all retries."
    )
    latest_lag_ms: Optional[float] = Field(
        None,
        description=(
            "Publish-to-apply latency, in milliseconds, of the most recently "
            "processed event. Null until the first event flows through."
        ),
    )
    max_lag_ms: Optional[float] = Field(
        None,
        description="Maximum publish-to-apply latency (ms) observed since boot.",
    )
    failed_events: list[FailedEventEntry] = Field(
        default_factory=list,
        description="Most recent terminally failed events (capped at 100).",
    )

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "applied_count": 1234,
                "failed_count": 0,
                "latest_lag_ms": 47.3,
                "max_lag_ms": 152.8,
                "failed_events": [],
            }
        }
    )
