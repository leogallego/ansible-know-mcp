"""Direct tests for ansible_know.retry (shared retry policy).

Pins the policy constants as literals so a constant mutation cannot
slip through tests that import the constant under test (#284 review).
"""

from __future__ import annotations

import logging

import httpx
import pytest

from ansible_know.errors import AnsibleKnowError
from ansible_know.retry import (
    MAX_RETRY_ATTEMPTS,
    MAX_RETRY_DELAY,
    RETRYABLE_STATUS_CODES,
    get_with_retries,
    parse_retry_after,
)

logger = logging.getLogger("ansible_know.test")


class TestPolicyContract:
    """Literal pins: the policy must not drift silently."""

    def test_max_retry_attempts_is_three(self):
        assert MAX_RETRY_ATTEMPTS == 3

    def test_max_retry_delay_is_thirty(self):
        assert MAX_RETRY_DELAY == 30.0

    def test_retryable_status_codes(self):
        assert RETRYABLE_STATUS_CODES == {429, 500, 502, 503, 504}


class TestParseRetryAfterDirect:
    def test_hostile_header_capped(self):
        resp = httpx.Response(429, headers={"Retry-After": "999999"})
        assert parse_retry_after(resp, attempt=0) == MAX_RETRY_DELAY

    def test_non_numeric_header_falls_back(self):
        resp = httpx.Response(429, headers={"Retry-After": "abc"})
        assert parse_retry_after(resp, attempt=1) == 2.0

    def test_negative_header_clamped_to_zero(self):
        resp = httpx.Response(429, headers={"Retry-After": "-5"})
        assert parse_retry_after(resp, attempt=0) == 0.0


def _client_with(responses, requests_log):
    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        idx = min(len(requests_log) - 1, len(responses) - 1)
        resp = responses[idx]
        if isinstance(resp, BaseException):
            raise resp
        return resp

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=30.0)


class TestGetWithRetriesDirect:
    @pytest.mark.asyncio
    async def test_redirect_is_terminal_single_attempt(self):
        requests_log = []
        async with _client_with([httpx.Response(301)], requests_log) as client:
            with pytest.raises(AnsibleKnowError, match="HTTP 301"):
                await get_with_retries(
                    client, "https://example.com/x",
                    logger=logger, context="probe",
                )
        assert len(requests_log) == 1, "3xx must fail fast (no retry)"

    @pytest.mark.asyncio
    async def test_success_returns_without_sleep(self, monkeypatch):
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        monkeypatch.setattr("ansible_know.retry.asyncio.sleep", fake_sleep)
        requests_log = []
        async with _client_with(
            [httpx.Response(200, text="ok")], requests_log,
        ) as client:
            resp = await get_with_retries(
                client, "https://example.com/x",
                logger=logger, context="probe",
            )
        assert resp.status_code == 200
        assert sleeps == [], "success must not sleep"

    @pytest.mark.asyncio
    async def test_hostile_retry_after_capped_in_loop(self, monkeypatch):
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        monkeypatch.setattr("ansible_know.retry.asyncio.sleep", fake_sleep)
        requests_log = []
        responses = [
            httpx.Response(429, headers={"Retry-After": "999999"}),
            httpx.Response(200, text="ok"),
        ]
        async with _client_with(responses, requests_log) as client:
            resp = await get_with_retries(
                client, "https://example.com/x",
                logger=logger, context="probe",
            )
        assert resp.status_code == 200
        assert sleeps == [MAX_RETRY_DELAY], (
            "hostile Retry-After must be capped inside the retry loop"
        )
