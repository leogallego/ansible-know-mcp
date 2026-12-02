"""Unit tests for the advisory soft-skip classifier (#297/#298).

Tests the decision function directly — no network, no markers needed.
The classifier contract: only upstream *timeouts* of specific types
(or galaxy.py's typed provenance marker) soft-skip; everything else,
especially assertion failures and non-timeout transport errors, must
stay visible.
"""

from __future__ import annotations

import httpx
import pytest

from tests.integration.conftest import _classify_timeout

try:
    from fastmcp.exceptions import ToolError
except ImportError:  # pragma: no cover
    ToolError = None

from ansible_know.errors import GalaxyError


def _excinfo(exc: BaseException):
    with pytest.raises(Exception) as excinfo:
        raise exc
    return excinfo


class TestDirectTypes:
    def test_read_timeout_skips(self):
        info = _excinfo(httpx.ReadTimeout("peer closed"))
        assert _classify_timeout(info) == "ReadTimeout"

    def test_connect_timeout_skips(self):
        info = _excinfo(httpx.ConnectTimeout("too slow"))
        assert _classify_timeout(info) == "ConnectTimeout"

    def test_pool_timeout_does_not_skip(self):
        """Local pool exhaustion may be a product bug — stay visible."""
        info = _excinfo(httpx.PoolTimeout("local pool exhausted"))
        assert _classify_timeout(info) is None

    def test_assertion_error_never_skips(self):
        info = _excinfo(AssertionError("expected 'timed out' in output"))
        assert _classify_timeout(info) is None


class TestWrappedProvenance:
    def test_galaxy_error_with_provenance_marker_skips(self):
        """galaxy.py's typed provenance is the contract for discovery timeouts."""
        info = _excinfo(GalaxyError(
            "Could not discover Galaxy API root for server 'default' — "
            "no 'available_versions' found. Last request error: ReadTimeout."
        ))
        assert _classify_timeout(info) == "ReadTimeout"

    def test_galaxy_error_http_provenance_does_not_skip(self):
        """A final HTTP-status failure is not a timeout — stay visible."""
        info = _excinfo(GalaxyError(
            "Could not discover Galaxy API root — Last request error: HTTP 500."
        ))
        assert _classify_timeout(info) is None

    def test_galaxy_error_without_marker_does_not_skip(self):
        """A server literally named 'ReadTimeout' must not soft-skip (2nd review)."""
        info = _excinfo(GalaxyError(
            "Galaxy server 'ReadTimeout' failed: API version unsupported"
        ))
        assert _classify_timeout(info) is None

    def test_product_wrapped_pool_timeout_does_not_skip(self):
        """galaxy.py translates ALL transport errors to 'Galaxy connection
        timed out' — chain provenance (PoolTimeout) must override the
        wrapper text (2nd review, finding 4)."""
        wrapped = GalaxyError("Galaxy connection timed out")
        wrapped.__cause__ = httpx.PoolTimeout("local pool exhausted")
        info = _excinfo(wrapped)
        assert _classify_timeout(info) is None

    def test_product_wrapped_read_timeout_skips(self):
        wrapped = GalaxyError("Galaxy connection timed out")
        wrapped.__cause__ = httpx.ReadTimeout("peer closed")
        info = _excinfo(wrapped)
        assert _classify_timeout(info) == "ReadTimeout"

    @pytest.mark.skipif(ToolError is None, reason="fastmcp unavailable")
    def test_tool_error_connection_reset_does_not_skip(self):
        """Path-leak style assertion payloads must stay visible."""
        info = _excinfo(ToolError('{"error": "connection reset /tmp/token"}'))
        assert _classify_timeout(info) is None

    def test_chain_cycle_terminates(self):
        """Pathological cause/context cycles must not hang the classifier."""
        a: ValueError = ValueError("a")
        b: ValueError = ValueError("b")
        b.__cause__ = a
        a.__context__ = b
        info = _excinfo(a)
        assert _classify_timeout(info) is None

    def test_mid_chain_assertion_fails(self):
        """An AssertionError anywhere in the chain keeps the test visible."""
        inner = AssertionError("timed out")
        outer = GalaxyError("wrapped")
        outer.__cause__ = inner
        info = _excinfo(outer)
        assert _classify_timeout(info) is None
