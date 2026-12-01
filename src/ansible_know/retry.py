"""Shared HTTP retry/backoff helpers.

Used by both the runtime doc-fetching path (docs.py) and the build-time
manifest builder (manifest_builder.py). Contains no module state — only
constants, a pure Retry-After parser, and an idempotent-safe request
retry loop — so runtime and build-time behavior stay independent while
sharing one well-tested policy.
"""

from __future__ import annotations

import asyncio
import logging
import math

import httpx

from ansible_know.config import USER_AGENT
from ansible_know.errors import AnsibleKnowError

MAX_RETRY_ATTEMPTS = 3
RETRY_BACKOFF_BASE = 2.0
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
MAX_RETRY_DELAY = 30.0

__all__ = [
    "MAX_RETRY_ATTEMPTS",
    "MAX_RETRY_DELAY",
    "RETRYABLE_STATUS_CODES",
    "RETRY_BACKOFF_BASE",
    "get_with_retries",
    "parse_retry_after",
]


def parse_retry_after(resp: httpx.Response, attempt: int) -> float:
    """Extract retry delay from Retry-After header or use exponential backoff.

    Caps the delay at MAX_RETRY_DELAY so a hostile or misconfigured
    header cannot stall the caller.
    """
    header = resp.headers.get("retry-after", "")
    if header:
        try:
            delay = float(header)
            if math.isfinite(delay):
                return max(0.0, min(delay, MAX_RETRY_DELAY))
        except ValueError:
            pass
    return min(RETRY_BACKOFF_BASE ** attempt, MAX_RETRY_DELAY)


async def get_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    logger: logging.Logger,
    context: str,
    timeout: float = 30.0,
) -> httpx.Response:
    """GET ``url`` with bounded retries on transient failures.

    Retries RETRYABLE_STATUS_CODES (honoring Retry-After) and
    httpx.TransportError with exponential backoff, up to
    MAX_RETRY_ATTEMPTS total attempts. Raises AnsibleKnowError with
    ``context`` when attempts are exhausted or the status is terminal
    (e.g. 404 fails immediately).

    Every request carries the honest project User-Agent (#284/#169).
    ``client`` is reused across attempts — callers should pass a shared
    client rather than creating one per call (#118).
    """
    last_error: str = ""
    attempts_made = 0
    for attempt in range(MAX_RETRY_ATTEMPTS):
        attempts_made = attempt + 1
        try:
            resp = await client.get(
                url, timeout=timeout, headers={"User-Agent": USER_AGENT},
            )
        except httpx.TransportError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < MAX_RETRY_ATTEMPTS - 1:
                delay = min(RETRY_BACKOFF_BASE ** attempt, MAX_RETRY_DELAY)
                logger.debug(
                    "%s attempt %d/%d failed (%s), retrying in %.1fs",
                    context, attempt + 1, MAX_RETRY_ATTEMPTS,
                    type(exc).__name__, delay,
                )
                await asyncio.sleep(delay)
                continue
            break

        if resp.status_code not in RETRYABLE_STATUS_CODES:
            if resp.is_success:
                return resp
            last_error = f"HTTP {resp.status_code}"
            break

        last_error = f"HTTP {resp.status_code}"
        if attempt < MAX_RETRY_ATTEMPTS - 1:
            delay = parse_retry_after(resp, attempt)
            logger.debug(
                "%s attempt %d/%d got %d, retrying in %.1fs",
                context, attempt + 1, MAX_RETRY_ATTEMPTS,
                resp.status_code, delay,
            )
            await asyncio.sleep(delay)
            continue

    raise AnsibleKnowError(
        f"{context}: failed after {attempts_made} attempt"
        f"{'s' if attempts_made != 1 else ''} ({last_error})"
    )
