"""Unit tests for the advisory soft-skip classifier (#297/#298).

Tests the decision function directly — no network, no markers needed.
The classifier contract: only upstream *timeouts* of specific types
(or galaxy.py's typed provenance marker) soft-skip; everything else,
especially assertion failures and non-timeout transport errors, must
stay visible.
"""

from __future__ import annotations

import contextlib
import json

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
        """galaxy.py translates all TimeoutExceptions to 'Galaxy connection
        timed out' (other request errors to 'Galaxy connection error:
        <Type>') — chain provenance (PoolTimeout) must override the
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


def _mock_transport(discovery: dict, call_exc: Exception) -> httpx.MockTransport:
    """First request (discovery) succeeds; every later request raises."""
    state = {"discovered": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if not state["discovered"]:
            state["discovered"] = True
            return httpx.Response(200, json=discovery)
        raise call_exc

    return httpx.MockTransport(handler)


class TestRealEmitterConsumerContract:
    """The REAL product emitter against the REAL classifier (3rd review).

    Round-3 finding 1: the marker was only emitted on the discovery
    path, so a genuine ReadTimeout *after* successful discovery —
    aggregated ("All Galaxy servers failed: …") and serialized into a
    ToolError with the exception chain destroyed — failed the advisory
    job instead of soft-skipping. These tests drive the real
    GalaxyClient (v3 and v1) over MockTransport and feed the resulting
    messages through the real classifier.
    """

    @staticmethod
    @contextlib.asynccontextmanager
    async def _client(base_url: str, discovery: dict, call_exc: Exception):
        """Yield a real GalaxyClient; close the injected HTTP client.

        Galaxy clients deliberately do not close caller-owned HTTP
        clients, so the test owns its lifecycle (4th review, finding 4).
        """
        from ansible_know.galaxy import GalaxyClient

        async with httpx.AsyncClient(
            transport=_mock_transport(discovery, call_exc)
        ) as http:
            yield GalaxyClient(base_url=base_url, http_client=http)

    @pytest.mark.asyncio
    async def test_post_discovery_read_timeout_classifies(self):
        """The round-3 finding-1 vector: timeout after successful discovery."""
        async with self._client(
            "https://galaxy.test/api",
            {"available_versions": {"v3": "v3/"}},
            httpx.ReadTimeout("peer closed"),
        ) as client:
            with pytest.raises(GalaxyError) as excinfo:
                await client.search_collections("network")
        message = str(excinfo.value)
        assert "Last request error: ReadTimeout." in message
        assert _classify_timeout(excinfo) == "ReadTimeout"

    @pytest.mark.asyncio
    async def test_post_discovery_pool_timeout_stays_visible(self):
        """PoolTimeout after discovery: marker names it, regex doesn't match."""
        async with self._client(
            "https://galaxy.test/api",
            {"available_versions": {"v3": "v3/"}},
            httpx.PoolTimeout("local pool exhausted"),
        ) as client:
            with pytest.raises(GalaxyError) as excinfo:
                await client.search_collections("network")
        assert "Last request error: PoolTimeout." in str(excinfo.value)
        assert _classify_timeout(excinfo) is None

    @pytest.mark.asyncio
    async def test_v1_post_discovery_read_timeout_classifies(self):
        from ansible_know.galaxy_v1 import GalaxyV1Client

        async with httpx.AsyncClient(
            transport=_mock_transport(
                {"available_versions": {"v1": "v1/"}},
                httpx.ReadTimeout("peer closed"),
            )
        ) as http:
            async with GalaxyV1Client(
                base_url="https://galaxy.test/api", http_client=http,
            ) as client:
                with pytest.raises(GalaxyError) as excinfo:
                    await client.search_roles("network")
        assert "Last request error: ReadTimeout." in str(excinfo.value)
        assert _classify_timeout(excinfo) == "ReadTimeout"

    @pytest.mark.asyncio
    async def test_v1_discovery_timeout_classifies(self):
        """v1 discovery now records the same typed provenance as v3."""
        from ansible_know.galaxy_v1 import GalaxyV1Client

        def always_timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("peer closed")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(always_timeout)
        ) as http:
            async with GalaxyV1Client(
                base_url="https://galaxy.test/api", http_client=http,
            ) as client:
                with pytest.raises(GalaxyError) as excinfo:
                    await client.search_roles("network")
        assert "Last request error: ReadTimeout." in str(excinfo.value)
        assert _classify_timeout(excinfo) == "ReadTimeout"

    @pytest.mark.skipif(ToolError is None, reason="fastmcp unavailable")
    @pytest.mark.asyncio
    async def test_aggregation_and_serialization_preserve_marker(self):
        """End-to-end shape of the round-3 finding-1 failure path.

        search_galaxy_collections aggregates per-server errors into
        "All Galaxy servers failed: <server>: <msg>"; the MCP tool layer
        then serializes that text into a ToolError with NO exception
        chain. The message-borne marker must survive both hops.
        """
        from ansible_know.galaxy import GalaxyClient
        from ansible_know.galaxy_config import GalaxyServerConfig
        from ansible_know.resolution import search_galaxy_collections
        from ansible_know.validation import sanitize_error

        config = GalaxyServerConfig(name="public", url="https://galaxy.test/api")

        async with httpx.AsyncClient(
            transport=_mock_transport(
                {"available_versions": {"v3": "v3/"}},
                httpx.ReadTimeout("peer closed"),
            )
        ) as http:

            def factory(server, http_client=None):
                return GalaxyClient(
                    base_url=server.url,
                    http_client=http,
                    server_name=server.name,
                )

            with pytest.raises(GalaxyError) as excinfo:
                await search_galaxy_collections(
                    query="network", galaxy_servers=[config], client_factory=factory,
                )
        aggregated = str(excinfo.value)
        assert "All Galaxy servers failed" in aggregated
        assert "Last request error: ReadTimeout." in aggregated

        # MCP serialization: text only, chain destroyed.
        tool_error = ToolError(
            json.dumps({"error": sanitize_error(aggregated)})
        )
        assert tool_error.__cause__ is None and tool_error.__context__ is None
        info = _excinfo(tool_error)
        assert _classify_timeout(info) == "ReadTimeout"
