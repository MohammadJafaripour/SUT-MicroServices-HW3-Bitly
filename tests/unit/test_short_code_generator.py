"""Unit tests for :class:`ShortCodeGenerator`.

These tests verify the two invariants that downstream components rely on:

* Every generated code is a valid :class:`ShortCode` -- length in
  ``[7, 10]`` with characters drawn from the 62-char alphabet
  ``[A-Z, a-z, 0-9]`` (Requirement 1.1).
* Length sampling is approximately uniform across the four allowed lengths
  so the collision-retry budget in :class:`CreateLinkHandler` stays small
  under the stated 100 req/s ceiling (Requirement 1.3).

A seeded :class:`random.Random` is injected to keep the tests deterministic
while still exercising the same code path the production generator uses.

Validates: Requirements 1.1, 1.3
"""

from __future__ import annotations

import random
import string

import pytest

from url_shortener.domain.value_objects import ShortCode
from url_shortener.infrastructure.short_code_generator import ShortCodeGenerator


# The 62-char alphabet defined by the generator. Mirrored here so the test
# is self-contained and would catch a regression that silently changed the
# generator's alphabet.
_ALPHABET = set(string.ascii_uppercase + string.ascii_lowercase + string.digits)
_ALLOWED_LENGTHS = {7, 8, 9, 10}


# ---------------------------------------------------------------------------
# Determinism wrapper
# ---------------------------------------------------------------------------


@pytest.fixture
def generator() -> ShortCodeGenerator:
    """A generator seeded for reproducible test output.

    The seed value is arbitrary; what matters is that it is fixed so any
    distribution / alphabet assertion below is repeatable across runs.
    """
    return ShortCodeGenerator(rng=random.Random(0xC0FFEE))


# ---------------------------------------------------------------------------
# Format invariants (Req 1.1)
# ---------------------------------------------------------------------------


class TestShortCodeFormat:
    def test_generate_returns_short_code_value_object(
        self, generator: ShortCodeGenerator
    ) -> None:
        code = generator.generate()
        assert isinstance(code, ShortCode)

    def test_every_generated_code_satisfies_length_invariant(
        self, generator: ShortCodeGenerator
    ) -> None:
        # Pull a healthy sample so the assertion exercises every branch of
        # the length distribution.
        for _ in range(200):
            code = generator.generate()
            assert 7 <= len(code.value) <= 10

    def test_every_generated_code_uses_alphabet_only(
        self, generator: ShortCodeGenerator
    ) -> None:
        for _ in range(200):
            code = generator.generate()
            assert set(code.value).issubset(_ALPHABET), (
                f"unexpected characters in {code.value!r}"
            )

    def test_default_constructor_uses_secrets_and_still_validates(self) -> None:
        # Without an injected RNG the generator falls back to ``secrets``.
        # We can't assert anything about determinism here, just that the
        # output continues to satisfy the ``ShortCode`` invariant.
        gen = ShortCodeGenerator()
        for _ in range(20):
            code = gen.generate()
            assert isinstance(code, ShortCode)
            assert 7 <= len(code.value) <= 10
            assert set(code.value).issubset(_ALPHABET)


# ---------------------------------------------------------------------------
# Length distribution (Req 1.3)
# ---------------------------------------------------------------------------


class TestShortCodeDistribution:
    def test_length_sample_covers_at_least_three_of_the_four_lengths(
        self, generator: ShortCodeGenerator
    ) -> None:
        # With 200 samples and a uniform distribution over {7, 8, 9, 10},
        # the probability of missing two or more lengths is astronomically
        # small. Asserting >= 3 distinct lengths gives us a stable signal
        # that the generator is not stuck on a single length while still
        # allowing for the (vanishing) chance of one length being absent.
        lengths = {len(generator.generate().value) for _ in range(200)}
        assert lengths.issubset(_ALLOWED_LENGTHS)
        assert len(lengths) >= 3, (
            f"expected at least 3 distinct lengths, observed {sorted(lengths)}"
        )

    def test_alphabet_sample_covers_all_three_character_classes(
        self, generator: ShortCodeGenerator
    ) -> None:
        # Confirms uppercase, lowercase, and digit characters are each used.
        chars: set[str] = set()
        for _ in range(200):
            chars.update(generator.generate().value)
        assert chars & set(string.ascii_uppercase), "no uppercase letters seen"
        assert chars & set(string.ascii_lowercase), "no lowercase letters seen"
        assert chars & set(string.digits), "no digits seen"

    def test_seeded_rng_yields_deterministic_sequence(self) -> None:
        # Two generators seeded identically must produce identical output;
        # this guards against accidental use of an unseeded global RNG.
        gen_a = ShortCodeGenerator(rng=random.Random(42))
        gen_b = ShortCodeGenerator(rng=random.Random(42))
        seq_a = [gen_a.generate().value for _ in range(10)]
        seq_b = [gen_b.generate().value for _ in range(10)]
        assert seq_a == seq_b
