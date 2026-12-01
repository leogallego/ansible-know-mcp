"""Shared SSO security contract for Galaxy v3 and standalone-role clients."""

from unittest.mock import AsyncMock

import httpx
import pytest

from ansible_know.errors import GalaxyError
from ansible_know.galaxy import GalaxyClient
from ansible_know.galaxy_v1 import GalaxyV1Client

CLIENTS = [GalaxyClient, GalaxyV1Client]


@pytest.mark.parametrize("client_type", CLIENTS)
@pytest.mark.parametrize("verify", [True, False])
@pytest.mark.parametrize("url", [
    "http://sso.example/token", "HTTP://sso.example/token", "ftp://sso.example/token", "/token",
])
async def test_non_https_auth_rejected_before_post(client_type, verify, url):
    transport = AsyncMock()
    client = client_type(http_client=transport, token="offline-secret", auth_url=url, verify=verify)

    with pytest.raises(GalaxyError, match="HTTPS"):
        await client._resolve_auth_headers()
    transport.post.assert_not_awaited()


@pytest.mark.parametrize("client_type", CLIENTS)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("target", ["http://sso.example/token", "https://other.example/token"])
async def test_sso_redirects_are_not_followed(client_type, status, target):
    requests = []

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(status, headers={"Location": target})
        return httpx.Response(200, json={"access_token": "should-not-be-returned"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True) as transport:
        client = client_type(
            http_client=transport, token="offline-secret", auth_url="https://sso.example/token",
        )
        with pytest.raises(GalaxyError, match="SSO token exchange failed"):
            await client._resolve_auth_headers()
    assert len(requests) == 1
    assert requests[0].url == "https://sso.example/token"


@pytest.mark.parametrize("client_type", CLIENTS)
async def test_https_token_exchange_and_token_cache_preserved(client_type):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"access_token": "access-token"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as transport:
        client = client_type(http_client=transport, token="offline-secret", auth_url="HTTPS://sso.example/token")
        assert await client._resolve_auth_headers() == {
            "Accept": "application/json", "Authorization": "Bearer access-token",
        }
        await client._resolve_auth_headers()
    assert len(requests) == 1
    assert requests[0].method == "POST"
