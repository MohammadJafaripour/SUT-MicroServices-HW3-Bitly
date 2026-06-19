"""Unit tests for the domain value objects.

Covers ``ShortCode``, ``LongURL``, and ``LinkStatus``. Each test exercises
the format invariants documented in the value-object module so that any
regression in validation logic is caught at the domain boundary.

Validates: Requirements 1.1, 1.5, 2.6, 3.7, 5.5
"""

from __future__ import annotations

import pytest

from url_shortener.domain.value_objects import (
    InvalidLongURLError,
    InvalidShortCodeError,
    LinkStatus,
    LongURL,
    ShortCode,
)


# ---------------------------------------------------------------------------
# ShortCode -- length and alphabet invariants (Req 1.1, 2.6, 3.7, 5.5)
# ---------------------------------------------------------------------------


class TestShortCodeValid:
    """Inputs that satisfy the 7--10 character ``[A-Za-z0-9]`` invariant."""

    @pytest.mark.parametrize(
        "value",
        [
            "abcdefg",        # length 7  (lower bound)
            "abcdefgh",       # length 8
            "abcdefghi",      # length 9
            "abcdefghij",     # length 10 (upper bound)
            "ABCDEFG",        # uppercase only
            "1234567",        # digits only
            "Abc123Z",        # mixed
            "aB3dE9k",
        ],
    )
    def test_accepts_valid_short_code(self, value: str) -> None:
        sc = ShortCode(value)
        assert sc.value == value

    def test_short_code_is_value_equal(self) -> None:
        # Frozen dataclass: two ShortCodes with the same value are equal/hashable.
        a = ShortCode("abc1234")
        b = ShortCode("abc1234")
        assert a == b
        assert hash(a) == hash(b)


class TestShortCodeInvalid:
    """Inputs that violate the length or alphabet invariants."""

    @pytest.mark.parametrize(
        "value",
        [
            "",               # empty
            "a",              # far below the lower bound
            "abcdef",         # length 6 (just below lower bound)
            "abcdefghijk",    # length 11 (just above upper bound)
            "abcdefghijklmnop",  # well above upper bound
        ],
    )
    def test_rejects_length_out_of_range(self, value: str) -> None:
        with pytest.raises(InvalidShortCodeError):
            ShortCode(value)

    @pytest.mark.parametrize(
        "value",
        [
            "abc-def",   # hyphen
            "abc def",   # space
            "abc/def",   # slash
            "abc.def",   # dot
            "abc_def",   # underscore
            "abc+def",   # plus
            "abcdéfg",   # non-ASCII letter
            "abcd€fg",   # non-ASCII symbol
            "abc!def",   # punctuation
        ],
    )
    def test_rejects_disallowed_characters(self, value: str) -> None:
        # Each example has a length within [7, 10] but contains a forbidden
        # character, so the alphabet check is what must reject it.
        assert 7 <= len(value) <= 10
        with pytest.raises(InvalidShortCodeError):
            ShortCode(value)

    def test_rejects_non_string_input(self) -> None:
        # The value object is documented to require a ``str``; passing other
        # types raises the domain-level error rather than leaking a TypeError.
        with pytest.raises(InvalidShortCodeError):
            ShortCode(1234567)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# LongURL -- length, scheme, and host invariants (Req 1.1, 1.5)
# ---------------------------------------------------------------------------


# A 2048-char URL: scheme + host + path padding. Used to exercise the upper
# length boundary without hard-coding a giant string literal.
_BASE_URL = "https://example.com/"          # 20 chars
_PADDING_2048 = "a" * (2048 - len(_BASE_URL))
URL_AT_LIMIT = _BASE_URL + _PADDING_2048    # exactly 2048 chars
URL_OVER_LIMIT = URL_AT_LIMIT + "b"         # exactly 2049 chars


class TestLongURLValid:
    """Inputs that satisfy length, scheme, and host invariants."""

    @pytest.mark.parametrize(
        "value",
        [
            "http://x",                          # minimal http URL
            "https://example.com",               # canonical https URL
            "http://example.com/",
            "https://example.com/path/to/page",
            "https://example.com/p?q=1&r=2",
            "https://example.com:8080/health",   # port
            "https://sub.example.co.uk/x",       # multi-level host
            "HTTP://Example.com/",               # case-insensitive scheme
            "HtTpS://Example.com/",
        ],
    )
    def test_accepts_valid_long_url(self, value: str) -> None:
        url = LongURL(value)
        assert url.value == value

    def test_accepts_url_at_max_length(self) -> None:
        # 2048 characters is the upper boundary and must be accepted.
        assert len(URL_AT_LIMIT) == 2048
        url = LongURL(URL_AT_LIMIT)
        assert url.value == URL_AT_LIMIT

    def test_long_url_is_value_equal(self) -> None:
        a = LongURL("https://example.com/foo")
        b = LongURL("https://example.com/foo")
        assert a == b
        assert hash(a) == hash(b)


class TestLongURLInvalid:
    """Inputs that violate length, scheme, or host invariants."""

    def test_rejects_empty_string(self) -> None:
        with pytest.raises(InvalidLongURLError):
            LongURL("")

    def test_rejects_url_over_max_length(self) -> None:
        # 2049 characters is just past the upper boundary and must be rejected.
        assert len(URL_OVER_LIMIT) == 2049
        with pytest.raises(InvalidLongURLError):
            LongURL(URL_OVER_LIMIT)

    @pytest.mark.parametrize(
        "value",
        [
            "ftp://example.com",      # disallowed scheme
            "file:///etc/passwd",     # disallowed scheme
            "javascript:alert(1)",    # disallowed scheme
            "mailto:user@example.com",
            "ws://example.com",       # websocket scheme not allowed
        ],
    )
    def test_rejects_disallowed_scheme(self, value: str) -> None:
        with pytest.raises(InvalidLongURLError):
            LongURL(value)

    @pytest.mark.parametrize(
        "value",
        [
            "example.com",            # missing scheme entirely
            "//example.com/path",     # protocol-relative, no scheme
            "/just/a/path",           # path only
        ],
    )
    def test_rejects_missing_scheme(self, value: str) -> None:
        with pytest.raises(InvalidLongURLError):
            LongURL(value)

    @pytest.mark.parametrize(
        "value",
        [
            "http://",        # scheme but no host
            "https://",
            "http:///path",   # empty authority
        ],
    )
    def test_rejects_missing_host(self, value: str) -> None:
        with pytest.raises(InvalidLongURLError):
            LongURL(value)

    def test_rejects_non_string_input(self) -> None:
        with pytest.raises(InvalidLongURLError):
            LongURL(12345)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# LinkStatus -- enum surface (Req 1.1, 2.5)
# ---------------------------------------------------------------------------


class TestLinkStatus:
    """LinkStatus exposes the values stored by both Write and Read DBs."""

    def test_active_value(self) -> None:
        assert LinkStatus.ACTIVE.value == "active"

    def test_inactive_value(self) -> None:
        assert LinkStatus.INACTIVE.value == "inactive"

    def test_str_subclass_compares_equal_to_string(self) -> None:
        # LinkStatus inherits from ``str`` so it can be persisted directly and
        # compared against the wire/storage string form.
        assert LinkStatus.ACTIVE == "active"
        assert LinkStatus.INACTIVE == "inactive"

    def test_only_two_members(self) -> None:
        # Guard against accidental member additions which would break the
        # storage schema mapping documented in design.md.
        assert {m.value for m in LinkStatus} == {"active", "inactive"}
