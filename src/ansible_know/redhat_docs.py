"""Fetch docs.redhat.com pages as markdown over unauthenticated public HTTP.

The nested Red Hat Documentation MCP client was removed (#301): it sent no
``Authorization`` header, so the GA docs-mcp endpoint rejected it with HTTP
401, and the build-time manifest script lost its only data source. Red Hat
documentation pages are now fetched directly from docs.redhat.com (public
HTML → markdown) with soft-404 detection and ``/html/`` URL rewriting.

When public retrieval fails — bot protection, HTTP errors, soft-404 pages,
oversized or non-HTML responses — callers receive a credential-safe error
carrying connection guidance for the GA MCP server for Red Hat Documentation
(:data:`GA_SERVER_HINT`), to be connected directly in the AI client.
"""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import urlparse, urlunparse

import httpx

from ansible_know.async_utils import optional_http_client
from ansible_know.config import USER_AGENT
from ansible_know.errors import AnsibleKnowError, ValidationError
from ansible_know.text_utils import (
    clean_redhat_markdown,
    estimate_tokens,
    html_to_markdown,
)
from ansible_know.types import FetchDocResult
from ansible_know.validation import truncate_response, validate_doc_url

logger = logging.getLogger("ansible_know")

__all__ = [
    "GA_SERVER_HINT",
    "fetch_redhat_doc",
    "fetch_redhat_doc_http",
    "html_to_markdown",
]

# HTML pages are larger than Cloudflare markdown; modular AAP guides are ~1MB,
# but some html-single books exceed 2MB. Cap below manifests (5MB).
_MAX_DOC_FETCH_SIZE = 5_000_000
_RH_DOC_HOST = "docs.redhat.com"

# Actionable guidance returned when the public-HTML fetch fails (#300/#301).
# Fixed text only — never compose this from upstream exception messages,
# bodies, or headers.
GA_SERVER_HINT = (
    "Connect the GA MCP server for Red Hat Documentation directly in your AI "
    "client: https://docs-mcp.api.redhat.com/mcp (Streamable HTTP, OAuth). "
    "OpenCode: `opencode mcp add redhat-docs --url "
    "https://docs-mcp.api.redhat.com/mcp`, then `/mcps` to sign in. Use that "
    "server's fetch tool for this page. Setup for other clients: README "
    '"Red Hat product documentation". `search_docs(source="aap-2.7", ...)` '
    "and the other shipped AAP manifests still work locally."
)
_HTML_SEGMENT_RE = re.compile(r"/(html(?:-single)?)/")
_INDEX_SUFFIX_RE = re.compile(r"/index/?$")
# Soft-404 title/H1 only — must not match troubleshooting prose mentioning 404.
_SOFT_404_TITLE_RE = re.compile(
    r"^#\s*404\b.{0,40}\bpage not found\b",
    re.IGNORECASE,
)
_HTML_TITLE_RE = re.compile(r"<title[^>]*>([^<]+)</title>", re.IGNORECASE)
_HTML_SOFT_404_H1_RE = re.compile(
    r"<h1[^>]*>\s*404\b.{0,40}page\s+not\s+found",
    re.IGNORECASE,
)


def _is_soft_404_markdown(markdown: str) -> bool:
    """Return True when the first markdown H1 is a not-found title.

    Ignores leading non-heading noise (e.g. decorative image alt text that
    RH soft-404 pages emit before ``# 404: Page not found``).
    """
    match = re.search(r"^#\s+.+$", markdown, re.MULTILINE)
    if match is None:
        return False
    return bool(_SOFT_404_TITLE_RE.match(match.group(0)))


def _html_looks_soft_404(html: str) -> bool:
    """Cheap pre-convert check for RH SPA / soft not-found pages.

    Title must *start* with ``Page not found`` (RH soft-404 shape), not merely
    mention those words in a troubleshooting guide title.
    """
    head = html[:50_000]
    title = _HTML_TITLE_RE.search(head)
    if title and re.match(r"\s*page\s+not\s+found\b", title.group(1), re.IGNORECASE):
        return True
    return bool(_HTML_SOFT_404_H1_RE.search(head))


def _alternate_redhat_doc_url(url: str) -> str | None:
    """Return a rewritten docs.redhat.com URL without /html/ or /html-single/.

    AAP 2.6/2.7 modular guides are served at ``/{version}/{slug}``. Manifest
    entries often still include a ``/html/`` segment that 404s for 2.7 (2.6
    usually redirects). Returns None when no rewrite applies.
    """
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != _RH_DOC_HOST:
        return None
    path = _HTML_SEGMENT_RE.sub("/", parsed.path, count=1)
    path = _INDEX_SUFFIX_RE.sub("", path)
    if path == parsed.path:
        return None
    return urlunparse(parsed._replace(path=path or "/"))


def _finalize_doc_result(
    raw_markdown: str,
    source_url: str,
    max_tokens: int | None,
) -> FetchDocResult:
    """Clean markdown, gate tokens, and build FetchDocResult."""
    if raw_markdown.lstrip().startswith("{"):
        try:
            json.loads(raw_markdown)
        except json.JSONDecodeError:
            pass
        else:
            raise AnsibleKnowError(
                "URL appears to be a landing page, not a guide page. "
                "Use search_docs to find specific guide URLs."
            )

    content, title = clean_redhat_markdown(raw_markdown)
    content = truncate_response(content)
    tokens = estimate_tokens(content)

    if max_tokens is not None and tokens > max_tokens:
        raise AnsibleKnowError(
            f"Page has ~{tokens} tokens (max_tokens={max_tokens}). "
            "Fetch without max_tokens or increase the limit."
        )

    return {
        "content": content,
        "title": title,
        "tokens": tokens,
        "source_url": source_url,
    }


class _RedHatRetrievalError(AnsibleKnowError):
    """Expected public-HTML retrieval/response-validation failure.

    Private subtype used by :func:`fetch_redhat_doc` to distinguish HTTP
    retrieval and content-validation failures (which translate into GA
    guidance) from finalization/policy errors such as token-budget and
    landing-page rejections (which propagate unchanged). ``status_code``
    carries the upstream HTTP status when one is known, so guidance can
    cite it without embedding raw exception text.
    """

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class _RedHatPolicyError(AnsibleKnowError):
    """Host-boundary policy violation, raised unchanged to callers.

    Distinguished from :class:`_RedHatRetrievalError` so the public entry
    point does NOT translate it into GA-server guidance: refusing to follow
    a redirect off docs.redhat.com is a deliberate policy rejection, not a
    retrieval failure the GA server would solve.
    """


def _assert_redhat_host(resp: httpx.Response) -> None:
    if resp.url.host != _RH_DOC_HOST:
        raise _RedHatPolicyError(f"Redirect to unexpected domain: {resp.url.host}")


async def _http_get_once(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
) -> httpx.Response:
    resp = await client.get(url, headers=headers, follow_redirects=True, timeout=30.0)
    _assert_redhat_host(resp)
    return resp


async def _http_get_redhat_doc(
    client: httpx.AsyncClient,
    url: str,
) -> httpx.Response:
    """GET a docs.redhat.com page, rewriting /html/ on status or soft 404."""
    headers = {
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "User-Agent": USER_AGENT,
    }
    resp = await _http_get_once(client, url, headers)

    needs_rewrite = resp.status_code == 404 or (
        resp.status_code == 200 and _html_looks_soft_404(resp.text)
    )
    if not needs_rewrite:
        return resp

    alternate = _alternate_redhat_doc_url(url)
    if not alternate or alternate == url or alternate == str(resp.url):
        return resp

    logger.info(
        "docs.redhat.com returned not-found for %s; retrying rewritten URL %s",
        url, alternate,
    )
    return await _http_get_once(client, alternate, headers)


def _validate_redhat_http_response(resp: httpx.Response, url: str) -> None:
    _assert_redhat_host(resp)

    if len(resp.content) > _MAX_DOC_FETCH_SIZE:
        raise _RedHatRetrievalError(
            f"Response too large: {len(resp.content)} bytes (max {_MAX_DOC_FETCH_SIZE})"
        )

    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise _RedHatRetrievalError(
            f"docs.redhat.com returned HTTP {exc.response.status_code} for {url}",
            status_code=exc.response.status_code,
        ) from exc

    content_type = resp.headers.get("content-type", "")
    body_start = resp.text.lstrip()[:64].lower()
    looks_like_html = body_start.startswith("<!doctype") or body_start.startswith("<html")
    if (
        "text/html" not in content_type
        and "application/xhtml" not in content_type
        and not looks_like_html
    ):
        raise _RedHatRetrievalError(
            f"Expected HTML from docs.redhat.com but got {content_type!r} for {url}"
        )


async def fetch_redhat_doc_http(
    url: str,
    max_tokens: int | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> FetchDocResult:
    """Fetch a docs.redhat.com page over HTTP and convert HTML to markdown.

    Unauthenticated public fetch; stays on docs.redhat.com only. Raises
    :class:`_RedHatRetrievalError` for expected retrieval failures.
    """
    try:
        validate_doc_url(url)
    except ValidationError as exc:
        raise AnsibleKnowError(str(exc)) from exc
    if urlparse(url).netloc != _RH_DOC_HOST:
        raise AnsibleKnowError(
            "URL must start with https://docs.redhat.com/ for HTTP fallback"
        )

    async with optional_http_client(
        http_client, timeout=httpx.Timeout(30.0),
    ) as client:
        resp = await _http_get_redhat_doc(client, url)
        _validate_redhat_http_response(resp, url)

        markdown = html_to_markdown(resp.text)
        if not markdown.strip():
            raise _RedHatRetrievalError(
                f"No convertible documentation content found at {url}"
            )
        # Prefer HTML title/H1 check (survives leading img alts); markdown is backup.
        if _html_looks_soft_404(resp.text) or _is_soft_404_markdown(markdown):
            raise _RedHatRetrievalError(
                f"docs.redhat.com returned a not-found page for {url}"
            )

        return _finalize_doc_result(markdown, str(resp.url), max_tokens)


async def fetch_redhat_doc(
    url: str,
    max_tokens: int | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> FetchDocResult:
    """Fetch a docs.redhat.com page over unauthenticated public HTTP.

    The nested Red Hat Documentation MCP client was removed (#301): it sent
    no ``Authorization`` header, so the GA docs-mcp endpoint rejected it with
    HTTP 401. docs.redhat.com pages are now fetched directly (public HTML →
    markdown conversion, soft-404 detection, ``/html/`` rewriting).

    When public retrieval fails, the raised error carries GA-server
    connection guidance (:data:`GA_SERVER_HINT`) and is credential-safe —
    only the exception type name and, when known, the bounded HTTP status
    code; raw upstream exception text, bodies, and headers are never
    embedded. Token-budget and landing-page finalization errors keep their
    own actionable messages, as do host-boundary policy rejections (e.g. a
    redirect off docs.redhat.com).
    """
    try:
        return await fetch_redhat_doc_http(
            url, max_tokens=max_tokens, http_client=http_client,
        )
    except (_RedHatRetrievalError, httpx.HTTPError) as exc:
        raise _ga_guidance_error(exc) from exc


def _ga_guidance_error(exc: Exception) -> AnsibleKnowError:
    """Compose the credential-safe GA-server guidance error for a failed fetch."""
    if isinstance(exc, _RedHatRetrievalError) and exc.status_code is not None:
        cause = f"public HTML retrieval failed (HTTP {exc.status_code})"
    else:
        cause = f"public HTML retrieval failed ({type(exc).__name__})"
    return AnsibleKnowError(
        f"Could not retrieve the docs.redhat.com page: {cause}. {GA_SERVER_HINT}"
    )
