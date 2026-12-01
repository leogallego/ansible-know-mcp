"""Fixtures for integration tests, including the advisory network job.

The ``network (advisory)`` CI job runs live tests against external
services (Galaxy). Upstream timeouts made the job fail on different
tests run to run (#297), destroying its signal: a real network
regression was indistinguishable from a Galaxy bad day.

Policy (tightened per the #298 review):

- Classification is **provenance-based**: only the raised exception
  chain is inspected — never the rendered traceback, which embeds
  assertion messages and source lines that can contain signature words
  in genuine failures.
- ``AssertionError`` is **never** skippable: a real regression stays
  visible even if its message mentions a timeout word.
- Skippable by type, anywhere in the chain:
  ``httpx.ReadTimeout``/``ConnectTimeout``/``WriteTimeout``.
  Deliberately excluded: ``httpx.PoolTimeout`` (local client-pool
  exhaustion — a possible product bug, must stay visible).
- Wrapper exceptions whose translation erases the original type
  (``GalaxyError``, fastmcp's ``ToolError``) are matched by their
  **message text** against narrow timeout phrases only.
- The skip report uses the three-element ``(filename, lineno, reason)``
  form pytest requires — a bare string crashes JUnit serialization and
  ``-rs``.

The summarizer (`scripts/report_test_results.py`) counts skips as
clean but fails on ``passed == 0`` and (advisory only) on a
skip-majority report, so a total upstream outage cannot pass.
"""

from __future__ import annotations

import httpx
import pytest

from ansible_know.errors import GalaxyError

try:
    from fastmcp.exceptions import ToolError

    _WRAPPER_TYPES: tuple[type[BaseException], ...] = (GalaxyError, ToolError)
except ImportError:  # pragma: no cover — fastmcp is a runtime dependency
    _WRAPPER_TYPES = (GalaxyError,)

# Exception types skippable wherever they appear in the chain.
_TIMEOUT_TYPES = (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.WriteTimeout)

# Timeout phrases for wrapper-exception *messages* only. Never matched
# against the full traceback.
_TIMEOUT_MESSAGE_SIGNATURES = (
    "ReadTimeout",
    "ConnectTimeout",
    "WriteTimeout",
    "TimeoutError",
    "timed out",
)


def _exception_chain(exc: BaseException):
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _classify_timeout(excinfo) -> str | None:
    """Return a short reason if the failure is an upstream timeout."""
    chain = list(_exception_chain(excinfo.value))

    if any(isinstance(exc, AssertionError) for exc in chain):
        return None  # genuine regression — never skip

    for exc in chain:
        if isinstance(exc, _TIMEOUT_TYPES):
            return type(exc).__name__

    for exc in chain:
        if isinstance(exc, _WRAPPER_TYPES) and any(
            sig in str(exc) for sig in _TIMEOUT_MESSAGE_SIGNATURES
        ):
            return f"{type(exc).__name__} message"

    return None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()

    if rep.when != "call" or not rep.failed:
        return
    if item.get_closest_marker("network") is None:
        return
    if call.excinfo is None:
        return

    reason = _classify_timeout(call.excinfo)
    if reason is None:
        return

    rep.outcome = "skipped"
    filename, lineno, _ = item.location
    rep.longrepr = (
        filename,
        lineno,
        f"upstream connection issue ({reason}) — advisory network test "
        "soft-skipped, see #297",
    )
