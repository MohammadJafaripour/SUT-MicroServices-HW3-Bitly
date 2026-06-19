"""Domain value objects for the URL Shortener.

These types enforce format invariants at the domain boundary so the rest of
the system can rely on instances being well-formed. Construction with any
input that violates the invariant raises a domain-level exception, never
silently coerces.

Mapping to acceptance criteria:

- ``ShortCode`` enforces 7–10 characters from ``[A-Za-z0-9]``
  (Requirements 1.1, 2.6, 3.7, 5.5).
- ``LongURL`` enforces 1–2048 characters with an ``http`` or ``https``
  scheme and a non-empty host (Requirements 1.1, 1.5).
- ``LinkStatus`` enumerates the lifecycle states a Link can be in
  (Requirements 1.1, 2.1, 2.5).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlparse

__all__ = [
    "InvalidShortCodeError",
    "InvalidLongURLError",
    "ShortCode",
    "LongURL",
    "LinkStatus",
]


class InvalidShortCodeError(ValueError):
    """Raised when a string does not satisfy the ``ShortCode`` format invariant."""


class InvalidLongURLError(ValueError):
    """Raised when a string does not satisfy the ``LongURL`` format invariant."""


# --- ShortCode constraints ---------------------------------------------------

_SHORT_CODE_MIN_LEN = 7
_SHORT_CODE_MAX_LEN = 10
_SHORT_CODE_ALPHABET_RE = re.compile(r"^[A-Za-z0-9]+$")


# --- LongURL constraints -----------------------------------------------------

_LONG_URL_MIN_LEN = 1
_LONG_URL_MAX_LEN = 2048
_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})


class LinkStatus(str, Enum):
    """Lifecycle status of a :class:`Link`.

    The string values match the storage representation used by both the
    Write_DB and the Read_DB schemas (see ``design.md``).
    """

    ACTIVE = "active"
    INACTIVE = "inactive"


@dataclass(frozen=True, slots=True)
class ShortCode:
    """A 7–10 character alphanumeric identifier for a shortened link.

    Construction validates the format invariant defined by the requirements
    (length in ``[7, 10]``, characters drawn from ``[A-Z, a-z, 0-9]``).
    Invalid input raises :class:`InvalidShortCodeError`.
    """

    value: str

    def __post_init__(self) -> None:
        value = self.value
        if not isinstance(value, str):
            raise InvalidShortCodeError(
                f"short_code must be a string, got {type(value).__name__}"
            )
        length = len(value)
        if length < _SHORT_CODE_MIN_LEN or length > _SHORT_CODE_MAX_LEN:
            raise InvalidShortCodeError(
                "short_code length must be between "
                f"{_SHORT_CODE_MIN_LEN} and {_SHORT_CODE_MAX_LEN} characters, "
                f"got {length}"
            )
        if not _SHORT_CODE_ALPHABET_RE.fullmatch(value):
            raise InvalidShortCodeError(
                "short_code must contain only characters from [A-Za-z0-9]"
            )

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value


@dataclass(frozen=True, slots=True)
class LongURL:
    """A user-supplied destination URL.

    Enforces:

    - length in ``[1, 2048]`` characters,
    - scheme in ``{http, https}`` (case-insensitive),
    - a non-empty host component.

    Invalid input raises :class:`InvalidLongURLError`.
    """

    value: str

    def __post_init__(self) -> None:
        value = self.value
        if not isinstance(value, str):
            raise InvalidLongURLError(
                f"long_url must be a string, got {type(value).__name__}"
            )
        length = len(value)
        if length < _LONG_URL_MIN_LEN:
            raise InvalidLongURLError("long_url must not be empty")
        if length > _LONG_URL_MAX_LEN:
            raise InvalidLongURLError(
                "long_url length must be at most "
                f"{_LONG_URL_MAX_LEN} characters, got {length}"
            )

        # ``urlparse`` is lenient and rarely raises, but accessing
        # ``parsed.hostname`` can raise ``ValueError`` on malformed
        # authorities (for example, an invalid port). Treat any such
        # failure as an invalid URL rather than letting it leak.
        try:
            parsed = urlparse(value)
            scheme = parsed.scheme.lower()
            host = parsed.hostname
        except ValueError as exc:
            raise InvalidLongURLError(f"long_url is not a valid URL: {exc}") from exc

        if scheme not in _ALLOWED_URL_SCHEMES:
            allowed = ", ".join(sorted(_ALLOWED_URL_SCHEMES))
            raise InvalidLongURLError(
                f"long_url must use one of the schemes [{allowed}], "
                f"got '{parsed.scheme}'"
            )
        if not host:
            raise InvalidLongURLError("long_url must contain a non-empty host")

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.value
