"""Fixtures for integration tests, including the advisory network job.

The ``network (advisory)`` CI job runs live tests against external
services (Galaxy). Upstream timeouts made the job fail on different
tests run to run (#297), destroying its signal: a real network
regression was indistinguishable from a Galaxy bad day.

Policy (tightened per the two #298 reviews):

- Classification is **provenance-based**: only the raised exception
  chain is inspected — never the rendered traceback, which embeds
  assertion messages and source lines that can contain signature words
  in genuine failures.
- ``AssertionError`` is **never** skippable: a real regression stays
  visible even if its message mentions a timeout word.
- Skippable by type, anywhere in the chain:
  ``httpx.ReadTimeout``/``ConnectTimeout``/``WriteTimeout``.
- **Non-skippable transport provenance wins**: if the chain contains
  any *other* httpx transport/timeout error (``PoolTimeout``,
  ``ConnectError``, ``ReadError``, …), the test fails even when a
  wrapper message contains timeout text — the product translates all
  ``httpx.TimeoutException`` types to "Galaxy connection timed out"
  (other request errors to "Galaxy connection error: ``<Type>``"), so
  wrapper text alone cannot be trusted (2nd review, finding 4).
- Wrapper exceptions (``GalaxyError``, fastmcp's ``ToolError``) whose
  translation erases the original type are matched only via the typed
  provenance marker emitted by ``galaxy.py``
  (``Last request error: ReadTimeout``) — not by bare timeout words,
  which false-positive on e.g. a server literally named "ReadTimeout".
  The marker is emitted by the discovery path AND the post-discovery
  timeout translations (shared helper
  ``ansible_know.errors.request_error_provenance``); MCP aggregation
  and tool serialization destroy the exception chain but keep the
  message text, so the marker is what survives end-to-end (3rd
  review, finding 1).
- The skip report uses the three-element ``(filename, lineno, reason)``
  form pytest requires — a bare string crashes JUnit serialization and
  ``-rs``.

The summarizer (`scripts/report_test_results.py`) counts skips as
clean but fails on ``passed == 0`` and (advisory only) on a
skip-majority report, so a total upstream outage cannot pass.
"""

from __future__ import annotations

import re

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

# Any other httpx transport/timeout provenance in the chain makes the
# failure visible regardless of wrapper text (deliberately excludes
# PoolTimeout — local pool exhaustion may be a product bug — and
# connection-level errors, which the product cannot distinguish).
_ALL_TRANSPORT_TYPES = (httpx.TimeoutException, httpx.TransportError)

# The ONLY wrapper-text pattern that soft-skips: the typed provenance
# emitted by galaxy.py's discovery path. Marker format is a contract
# between the two files.
_PROVENANCE_MARKER = re.compile(
    r"Last request error: (ReadTimeout|ConnectTimeout|WriteTimeout)\b"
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

    # Known transport provenance we deliberately keep visible must not
    # be overridden by wrapper text (e.g. PoolTimeout wrapped into
    # "Galaxy connection timed out").
    if any(
        isinstance(exc, _ALL_TRANSPORT_TYPES)
        and not isinstance(exc, _TIMEOUT_TYPES)
        for exc in chain
    ):
        return None

    for exc in chain:
        if isinstance(exc, _TIMEOUT_TYPES):
            return type(exc).__name__

    for exc in chain:
        if isinstance(exc, _WRAPPER_TYPES):
            match = _PROVENANCE_MARKER.search(str(exc))
            if match:
                return match.group(1)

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
