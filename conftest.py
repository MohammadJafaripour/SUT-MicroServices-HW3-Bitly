"""Top-level pytest configuration.

Adds the `src/` directory to `sys.path` so tests can `import url_shortener` without
requiring an editable install. The `pyproject.toml` also declares the same path
under `[tool.pytest.ini_options].pythonpath`; this file makes the discovery work
even when pytest is invoked from a tooling context that ignores that setting.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
