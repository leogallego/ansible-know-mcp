"""Fixtures for integration tests, including the advisory network job.

The ``network (advisory)`` CI job runs live tests against external
services (Galaxy). Upstream timeouts made the job fail on different
tests run to run (#297), destroying its signal: a real network
regression was indistinguishable from a Galaxy bad day.

Policy: in network-marked tests, a failure whose traceback is an
upstream *timeout/connection* error is converted to a skip. Real
assertion failures and non-timeout errors still fail the job. If
*every* test in the job skips, the summarizer still reports
FAILED/NOT VERIFIED (its ``passed == 0`` rule), so a total outage
cannot masquerade as a green advisory run.
"""

from __future__ import annotations

import pytest

# Matched against the rendered traceback. Deliberately conservative:
# only upstream connection/timeout signatures, not assertion text.
_TIMEOUT_SIGNATURES = (
    "ReadTimeout",
    "ConnectTimeout",
    "PoolTimeout",
    "ConnectError",
    "RemoteProtocolError",
    "timed out",
    "TimeoutError",
    "connection reset",
    "ConnectionReset",
    "Galaxy connection timed out",
)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()

    if rep.when != "call" or not rep.failed:
        return
    if item.get_closest_marker("network") is None:
        return

    text = str(rep.longrepr)
    hit = next((sig for sig in _TIMEOUT_SIGNATURES if sig in text), None)
    if hit is None:
        return

    rep.outcome = "skipped"
    rep.longrepr = (
        f"upstream connection issue ({hit}) — advisory network test "
        "soft-skipped, see #297",
    )
