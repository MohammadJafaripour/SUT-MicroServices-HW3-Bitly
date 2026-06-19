"""Short code generation for new ``Link`` records.

The :class:`ShortCodeGenerator` produces fresh ``ShortCode`` value objects
that satisfy the format invariant defined in
``domain.value_objects.ShortCode``: 7–10 characters drawn uniformly from
``[A-Z, a-z, 0-9]``.

Mapping to acceptance criteria:

- Generated short codes are 7–10 chars from the 62-char alphabet
  (Requirement 1.1).
- Uniform sampling keeps the collision-retry loop short under the stated
  100 req/s ceiling (Requirement 1.3): with 62^7 ≈ 3.5 × 10^12 codes,
  five attempts is overwhelmingly sufficient.

Implementation notes:

- By default the generator uses :mod:`secrets` (``SystemRandom`` under the
  hood), which provides uniform sampling without exposing the global
  ``random`` module's state.
- Tests can inject a seeded :class:`random.Random` to obtain deterministic
  sequences without monkey-patching.
"""

from __future__ import annotations

import random
import secrets
import string
from typing import Optional

from url_shortener.domain.value_objects import ShortCode

__all__ = ["ShortCodeGenerator"]


# 62-character alphabet: [A-Z, a-z, 0-9].
_ALPHABET: str = string.ascii_uppercase + string.ascii_lowercase + string.digits

# Length is sampled uniformly from this inclusive range.
_MIN_LEN: int = 7
_MAX_LEN: int = 10


class ShortCodeGenerator:
    """Generates fresh, uniformly random short codes.

    Parameters
    ----------
    rng:
        Optional :class:`random.Random` instance. When supplied, both the
        length and the character draws use this generator, making outputs
        reproducible for tests. When ``None`` (the default), the generator
        falls back to :mod:`secrets` for each draw.
    """

    __slots__ = ("_rng",)

    def __init__(self, rng: Optional[random.Random] = None) -> None:
        self._rng = rng

    def generate(self) -> ShortCode:
        """Return a new :class:`ShortCode` with a uniformly random length and content."""
        rng = self._rng
        if rng is None:
            length = secrets.randbelow(_MAX_LEN - _MIN_LEN + 1) + _MIN_LEN
            value = "".join(secrets.choice(_ALPHABET) for _ in range(length))
        else:
            length = rng.randint(_MIN_LEN, _MAX_LEN)
            value = "".join(rng.choice(_ALPHABET) for _ in range(length))
        return ShortCode(value)
