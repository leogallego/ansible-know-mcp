"""Package version consistency.

``ansible_know.__version__`` must always match the version declared in
``pyproject.toml`` — the constant went stale once already (frozen at
0.1.0 through the 0.12.x releases) and nothing else guards the drift.
"""

from __future__ import annotations

import re
from pathlib import Path

import ansible_know


def test_version_constant_matches_pyproject():
    text = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    match = re.search(r'^version = "([^"]+)"', text, re.MULTILINE)
    assert match, "pyproject.toml has no version field"
    assert ansible_know.__version__ == match.group(1), (
        f"src/ansible_know/__init__.py __version__ ({ansible_know.__version__!r}) "
        f"does not match pyproject.toml ({match.group(1)!r})"
    )
