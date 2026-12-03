"""Unit tests for RedHatDocsClient (mocked httpx, no network)."""

from __future__ import annotations

import json
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from ansible_know.errors import AnsibleKnowError
from ansible_know.redhat_docs import (
    RedHatDocsClient,
    _is_auth_failure,
    fetch_redhat_doc,
    fetch_redhat_doc_http,
    html_to_markdown,
    parse_mcp_sse,
)
from ansible_know.text_utils import (
    _format_markdown_link,
    clean_redhat_markdown,
)


class TestParseMcpSse:
    """Tests for SSE response parsing."""

    def test_extracts_result_from_data_line(self):
        body = 'data: {"jsonrpc":"2.0","id":"abc","result":{"content":[{"type":"text","text":"hello"}]}}\n\n'
        parsed = parse_mcp_sse(body)
        assert parsed is not None
        assert "result" in parsed
        assert parsed["result"]["content"][0]["text"] == "hello"

    def test_extracts_error_from_data_line(self):
        body = 'data: {"jsonrpc":"2.0","id":"abc","error":{"code":-1,"message":"fail"}}\n\n'
        parsed = parse_mcp_sse(body)
        assert parsed is not None
        assert "error" in parsed

    def test_returns_none_when_data_has_no_result_or_error(self):
        body = "data: {}\n\n"
        parsed = parse_mcp_sse(body)
        assert parsed is None

    def test_skips_non_data_sse_lines(self):
        body = "event: message\nid: 123\nretry: 5000\n\n"
        parsed = parse_mcp_sse(body)
        assert parsed is None

    def test_returns_none_for_empty_body(self):
        assert parse_mcp_sse("") is None

    def test_handles_multiple_data_lines_returns_last_result(self):
        body = (
            'data: {"jsonrpc":"2.0","id":"1","result":{"content":[{"type":"text","text":"first"}]}}\n'
            'data: {"jsonrpc":"2.0","id":"2","result":{"content":[{"type":"text","text":"second"}]}}\n\n'
        )
        parsed = parse_mcp_sse(body)
        assert parsed["result"]["content"][0]["text"] == "second"


def _make_sse_response(content_text: str, session_id: str = "test-session") -> httpx.Response:
    """Build a mock httpx.Response with SSE body for a tool call result."""
    result = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "result": {
            "content": [{"type": "text", "text": content_text}],
        },
    }
    return httpx.Response(
        200,
        text=f"data: {json.dumps(result)}\n\n",
        headers={
            "content-type": "text/event-stream",
            "mcp-session-id": session_id,
        },
        request=httpx.Request("POST", "https://docs-mcp.api.redhat.com/mcp"),
    )


def _make_init_response(session_id: str = "test-session") -> httpx.Response:
    """Build a mock httpx.Response for MCP initialize."""
    result = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "result": {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "test", "version": "1.0"},
        },
    }
    return httpx.Response(
        200,
        text=f"data: {json.dumps(result)}\n\n",
        headers={
            "content-type": "text/event-stream",
            "mcp-session-id": session_id,
        },
        request=httpx.Request("POST", "https://docs-mcp.api.redhat.com/mcp"),
    )


def _make_notification_response(session_id: str = "test-session") -> httpx.Response:
    """Build a mock httpx.Response for notification (no body)."""
    return httpx.Response(
        200,
        text="",
        headers={"mcp-session-id": session_id},
        request=httpx.Request("POST", "https://docs-mcp.api.redhat.com/mcp"),
    )


class TestRedHatDocsClient:
    """Tests for RedHatDocsClient with mocked httpx."""

    @pytest.mark.asyncio
    async def test_fetch_returns_markdown(self):
        markdown = "# Installing AAP\n\nFollow these steps..."
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.post = AsyncMock(side_effect=[
            _make_init_response(),
            _make_notification_response(),
            _make_sse_response(markdown),
        ])
        mock_client.aclose = AsyncMock()

        client = RedHatDocsClient(http_client=mock_client)

        result = await client.fetch("https://docs.redhat.com/en/documentation/red_hat_ansible_automation_platform/2.7/install")
        assert result == markdown
        await client.close()

    @pytest.mark.asyncio
    async def test_fetch_retries_on_404(self):
        """Client reinitializes session and retries on 404."""
        markdown = "# Guide content"
        mock_client = AsyncMock(spec=httpx.AsyncClient)

        not_found = httpx.Response(
            404,
            text="Not Found",
            request=httpx.Request("POST", "https://docs-mcp.api.redhat.com/mcp"),
        )

        mock_client.post = AsyncMock(side_effect=[
            _make_init_response("session-1"),
            _make_notification_response("session-1"),
            not_found,
            _make_init_response("session-2"),
            _make_notification_response("session-2"),
            _make_sse_response(markdown, "session-2"),
        ])
        mock_client.aclose = AsyncMock()

        client = RedHatDocsClient(http_client=mock_client)

        result = await client.fetch("https://docs.redhat.com/some/page")
        assert result == markdown
        await client.close()

    @pytest.mark.asyncio
    async def test_fetch_raises_after_max_retries(self):
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        not_found = httpx.Response(
            404,
            text="Not Found",
            request=httpx.Request("POST", "https://docs-mcp.api.redhat.com/mcp"),
        )
        mock_client.post = AsyncMock(side_effect=[
            _make_init_response("s1"),
            _make_notification_response("s1"),
            not_found,
            _make_init_response("s2"),
            _make_notification_response("s2"),
            not_found,
            _make_init_response("s3"),
            _make_notification_response("s3"),
            not_found,
        ])
        mock_client.aclose = AsyncMock()

        client = RedHatDocsClient(http_client=mock_client)

        with pytest.raises(AnsibleKnowError, match="failed after"):
            await client.fetch("https://docs.redhat.com/broken")
        await client.close()

    @pytest.mark.asyncio
    async def test_fetch_unwraps_result_envelope(self):
        """MCP sometimes wraps content in {"result": "<content>"} envelope."""
        inner = "# Real markdown content"
        wrapped = json.dumps({"result": inner})
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.post = AsyncMock(side_effect=[
            _make_init_response(),
            _make_notification_response(),
            _make_sse_response(wrapped),
        ])
        mock_client.aclose = AsyncMock()

        client = RedHatDocsClient(http_client=mock_client)

        result = await client.fetch("https://docs.redhat.com/some/page")
        assert result == inner
        await client.close()

    @pytest.mark.asyncio
    async def test_fetch_landing_returns_json(self):
        """Landing page responses return structured JSON."""
        landing = json.dumps({
            "product": "Red Hat Ansible Automation Platform",
            "version": "2.7",
            "categoryTitles": {
                "Install": {
                    "description": "",
                    "titles": [
                        {"name": "Install AAP", "description": "Guide", "url": "https://docs.redhat.com/..."}
                    ],
                }
            },
        })
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.post = AsyncMock(side_effect=[
            _make_init_response(),
            _make_notification_response(),
            _make_sse_response(landing),
        ])
        mock_client.aclose = AsyncMock()

        client = RedHatDocsClient(http_client=mock_client)

        result = await client.fetch("https://docs.redhat.com/en/documentation/red_hat_ansible_automation_platform/2.7")
        parsed = json.loads(result)
        assert parsed["product"] == "Red Hat Ansible Automation Platform"
        await client.close()

    @pytest.mark.asyncio
    async def test_close_is_idempotent(self):
        client = RedHatDocsClient()
        await client.close()
        await client.close()

    @pytest.mark.asyncio
    async def test_close_does_not_close_shared_client(self):
        shared = AsyncMock(spec=httpx.AsyncClient)
        shared.aclose = AsyncMock()
        client = RedHatDocsClient(http_client=shared)
        await client.close()
        shared.aclose.assert_not_called()


class TestCleanRedhatMarkdown:
    """Tests for Red Hat docs markdown cleaning."""

    def test_extracts_title_from_h1(self):
        raw = "# Installing AAP\n\nSome content here."
        content, title = clean_redhat_markdown(raw)
        assert title == "Installing AAP"
        assert "Some content here" in content

    def test_strips_copy_link_artifacts(self):
        raw = "# Title\n\n## Section oneCopy linkLink copied to clipboard!\n\nContent."
        content, title = clean_redhat_markdown(raw)
        assert "Copy link" not in content
        assert "## Section one" in content

    def test_strips_legal_notice_section(self):
        raw = "# Title\n\n## Legal Notice\n\nCopyright stuff.\n\n## Real Section\n\nContent."
        content, title = clean_redhat_markdown(raw)
        assert "Legal Notice" not in content
        assert "Real Section" in content

    def test_collapses_excess_blank_lines(self):
        raw = "# Title\n\n\n\n\nContent."
        content, _ = clean_redhat_markdown(raw)
        assert "\n\n\n" not in content

    def test_returns_empty_for_empty_input(self):
        content, title = clean_redhat_markdown("")
        assert content == ""
        assert title == ""

    def test_handles_no_h1(self):
        raw = "Some content without a heading."
        content, title = clean_redhat_markdown(raw)
        assert title == ""
        assert "Some content" in content


class TestHtmlToMarkdown:
    """Tests for stdlib HTML→markdown conversion used by HTTP fallback."""

    def test_converts_article_headings_lists_and_code(self):
        html = """
        <html><body>
        <nav>Skip me</nav>
        <article>
          <h1>Install containerized AAP</h1>
          <p>Run the <code>install</code> playbook.</p>
          <h2>Procedure</h2>
          <ol>
            <li>Go to the install directory</li>
            <li>Run:
              <pre><code>ansible-playbook -i inventory install</code></pre>
            </li>
          </ol>
          <p>See <a href="https://docs.redhat.com/en/docs">more docs</a>.</p>
          <button>Copy link</button>
        </article>
        </body></html>
        """
        md = html_to_markdown(html)
        assert "# Install containerized AAP" in md
        assert "## Procedure" in md
        assert "`install`" in md
        assert "1. Go to the install directory" in md
        assert "```" in md
        assert "ansible-playbook -i inventory install" in md
        assert "[more docs](https://docs.redhat.com/en/docs)" in md
        assert "Skip me" not in md
        assert "Copy link" not in md

    def test_inline_tags_inside_anchor_stay_in_link_label(self):
        html = (
            '<article><p>See '
            '<a href="https://docs.redhat.com/en/docs">'
            'the <code>install</code> <strong>guide</strong>'
            "</a>.</p></article>"
        )
        md = html_to_markdown(html)
        assert "[the `install` **guide**](https://docs.redhat.com/en/docs)" in md
        assert md.count("`") == 2
        assert "`](" not in md

    def test_escapes_parens_in_href_and_brackets_in_label(self):
        html = (
            '<article><a href="https://docs.redhat.com/path_(copy)">'
            "see [notes]</a></article>"
        )
        md = html_to_markdown(html)
        assert r"[see \[notes\]](https://docs.redhat.com/path_(copy\))" in md

    def test_drops_javascript_href_keeps_label(self):
        html = '<article><a href="javascript:alert(1)">click</a></article>'
        md = html_to_markdown(html)
        assert "javascript:" not in md
        assert "click" in md
        assert "](" not in md

    def test_keeps_relative_https_style_paths(self):
        assert _format_markdown_link("Guide", "/en/documentation/foo") == (
            "[Guide](/en/documentation/foo)"
        )
        assert _format_markdown_link("Guide", "https://docs.redhat.com/x") == (
            "[Guide](https://docs.redhat.com/x)"
        )

    def test_empty_input(self):
        assert html_to_markdown("") == ""


def _html_response(
    body: str,
    url: str = "https://docs.redhat.com/en/documentation/red_hat_ansible_automation_platform/2.7/install-proc_installing_containerized_aap",
    status_code: int = 200,
) -> httpx.Response:
    return httpx.Response(
        status_code,
        text=body,
        headers={"content-type": "text/html;charset=utf-8"},
        request=httpx.Request("GET", url),
    )


class TestFetchRedhatDocFallback:
    """MCP-first fetch with narrow HTTP fallback on URL validation rejection."""

    AAP25_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.5/html-single/release_notes"
    )
    AAP27_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.7/html/"
        "install-proc_installing_containerized_aap"
    )

    @pytest.mark.asyncio
    async def test_mcp_success_does_not_invoke_http_fallback(self):
        """AAP 2.5-style URLs that MCP accepts must not hit HTTP fallback."""
        markdown = "# Release notes\n\nAAP 2.5 content."
        mock_client = AsyncMock()
        mock_client.fetch = AsyncMock(return_value=markdown)

        with patch(
            "ansible_know.redhat_docs.fetch_redhat_doc_http",
            new_callable=AsyncMock,
        ) as mock_http:
            result = await fetch_redhat_doc(self.AAP25_URL, client=mock_client)

        assert result["title"] == "Release notes"
        assert "AAP 2.5 content" in result["content"]
        mock_client.fetch.assert_awaited_once_with(self.AAP25_URL)
        mock_http.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_mcp_url_rejection_falls_back_to_http(self):
        """Modular AAP 2.7 URL rejected by MCP should use HTTP→markdown path."""
        mock_client = AsyncMock()
        mock_client.fetch = AsyncMock(
            side_effect=AnsibleKnowError(
                "MCP tool redhat_docs_fetch error: "
                "Not a valid Red Hat Documentation link"
            )
        )
        article_html = """
        <article>
          <h1>Install containerized Ansible Automation Platform</h1>
          <p>Run the install playbook after preparing the host.</p>
          <h2>Legal Notice</h2>
          <p>Copyright boilerplate.</p>
          <h2>Procedure</h2>
          <p>Real steps here.</p>
        </article>
        """
        rewritten = (
            "https://docs.redhat.com/en/documentation/"
            "red_hat_ansible_automation_platform/2.7/"
            "install-proc_installing_containerized_aap"
        )
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=_html_response(article_html, url=rewritten),
        )

        result = await fetch_redhat_doc(
            self.AAP27_URL, client=mock_client, http_client=mock_http,
        )

        assert result["title"] == "Install containerized Ansible Automation Platform"
        assert "Real steps here" in result["content"]
        assert "Legal Notice" not in result["content"]
        assert "Copyright boilerplate" not in result["content"]
        mock_client.fetch.assert_awaited_once_with(self.AAP27_URL)
        mock_http.get.assert_awaited()

    @pytest.mark.asyncio
    async def test_mcp_rejection_content_also_triggers_fallback(self):
        """URL rejection returned as tool text (not JSON-RPC error) still falls back."""
        mock_client = AsyncMock()
        mock_client.fetch = AsyncMock(
            return_value="Not a valid Red Hat Documentation link"
        )
        fallback_result = {
            "content": "# Guide\n\nBody.",
            "title": "Guide",
            "tokens": 3,
            "source_url": self.AAP27_URL,
        }
        with patch(
            "ansible_know.redhat_docs.fetch_redhat_doc_http",
            new_callable=AsyncMock,
            return_value=fallback_result,
        ) as mock_http:
            result = await fetch_redhat_doc(self.AAP27_URL, client=mock_client)

        assert result == fallback_result
        mock_http.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_non_url_mcp_errors_do_not_fallback(self):
        """Transport / generic MCP failures must not silently fall back to HTTP."""
        mock_client = AsyncMock()
        mock_client.fetch = AsyncMock(
            side_effect=AnsibleKnowError("MCP fetch failed after 3 retries")
        )

        with patch(
            "ansible_know.redhat_docs.fetch_redhat_doc_http",
            new_callable=AsyncMock,
        ) as mock_http:
            with pytest.raises(AnsibleKnowError, match="MCP fetch failed"):
                await fetch_redhat_doc(self.AAP27_URL, client=mock_client)

        mock_http.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_generic_invalid_url_error_does_not_fallback(self):
        """Bare 'Invalid URL' must not trigger HTTP fallback (too broad)."""
        mock_client = AsyncMock()
        mock_client.fetch = AsyncMock(side_effect=AnsibleKnowError("Invalid URL"))

        with patch(
            "ansible_know.redhat_docs.fetch_redhat_doc_http",
            new_callable=AsyncMock,
        ) as mock_http:
            with pytest.raises(AnsibleKnowError, match="Invalid URL"):
                await fetch_redhat_doc(self.AAP27_URL, client=mock_client)

        mock_http.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unrelated_not_a_valid_link_does_not_fallback(self):
        mock_client = AsyncMock()
        mock_client.fetch = AsyncMock(
            side_effect=AnsibleKnowError("not a valid temporary download link")
        )

        with patch(
            "ansible_know.redhat_docs.fetch_redhat_doc_http",
            new_callable=AsyncMock,
        ) as mock_http:
            with pytest.raises(AnsibleKnowError, match="temporary download"):
                await fetch_redhat_doc(self.AAP27_URL, client=mock_client)

        mock_http.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_http_fallback_rejects_redirect_off_docs_redhat(self):
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=httpx.Response(
                200,
                text="<html><article><h1>Nope</h1></article></html>",
                headers={"content-type": "text/html"},
                request=httpx.Request("GET", "https://evil.example/doc"),
            )
        )

        with pytest.raises(AnsibleKnowError, match="unexpected domain"):
            await fetch_redhat_doc_http(self.AAP27_URL, http_client=mock_http)

    @pytest.mark.asyncio
    async def test_http_fallback_revalidates_url_before_get(self):
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock()

        with pytest.raises(AnsibleKnowError, match="docs.redhat.com|docs.ansible.com"):
            await fetch_redhat_doc_http(
                "https://evil.example/doc", http_client=mock_http,
            )
        mock_http.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_http_fallback_rejects_ansible_com_url(self):
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock()

        with pytest.raises(AnsibleKnowError, match="docs.redhat.com"):
            await fetch_redhat_doc_http(
                "https://docs.ansible.com/projects/ansible/latest/",
                http_client=mock_http,
            )
        mock_http.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_http_fallback_soft_404_rewrites_html_segment(self):
        """HTTP 200 soft-404 on /html/ must retry rewritten slug (AAP 2.7)."""
        soft_404 = _html_response(
            "<html><head><title>Page not found | Red Hat Documentation</title></head>"
            "<main><h1>404: Page not found</h1></main></html>",
            url=self.AAP27_URL + "/index",
            status_code=200,
        )
        rewritten = (
            "https://docs.redhat.com/en/documentation/"
            "red_hat_ansible_automation_platform/2.7/"
            "install-proc_installing_containerized_aap"
        )
        ok = _html_response(
            "<article><h1>Install containerized AAP</h1>"
            "<p>Prepared host steps.</p></article>",
            url=rewritten,
            status_code=200,
        )
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(side_effect=[soft_404, ok])

        result = await fetch_redhat_doc_http(self.AAP27_URL, http_client=mock_http)

        assert result["title"] == "Install containerized AAP"
        assert "Prepared host steps" in result["content"]
        assert mock_http.get.await_count == 2
        assert "/html/" not in mock_http.get.await_args_list[1].args[0]

    @pytest.mark.asyncio
    async def test_http_fallback_rejects_soft_404_without_alternate(self):
        url = (
            "https://docs.redhat.com/en/documentation/"
            "red_hat_ansible_automation_platform/2.7/"
            "install-proc_installing_containerized_aap"
        )
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=_html_response(
                "<html><head><title>Page not found | Red Hat Documentation</title></head>"
                "<main><h1>404: Page not found</h1></main></html>",
                url=url,
                status_code=200,
            )
        )

        with pytest.raises(AnsibleKnowError, match="not-found page"):
            await fetch_redhat_doc_http(url, http_client=mock_http)
        assert mock_http.get.await_count == 1

    def test_soft_404_detector_ignores_troubleshooting_titles(self):
        from ansible_know.redhat_docs import _is_soft_404_markdown

        assert _is_soft_404_markdown("# 404: Page not found\n\nMissing.")
        assert _is_soft_404_markdown(
            "Cloud Image\n\n# 404: Page not found\n\nMissing."
        )
        assert not _is_soft_404_markdown(
            "# Troubleshooting HTTP 404 page not found errors\n\nDetails."
        )

    @pytest.mark.asyncio
    async def test_http_fallback_rejects_soft_404_with_leading_img_alt(self):
        """RH soft-404 pages often emit img alt text before the 404 H1."""
        url = (
            "https://docs.redhat.com/en/documentation/"
            "red_hat_ansible_automation_platform/2.7/"
            "install-proc_installing_containerized_aap"
        )
        html = (
            "<html><head><title>Page not found | Red Hat Documentation</title></head>"
            '<body><img alt="Cloud Image">'
            "<main><h1>404: Page not found</h1><p>missing</p></main></body></html>"
        )
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=_html_response(html, url=url, status_code=200)
        )

        with pytest.raises(AnsibleKnowError, match="not-found page"):
            await fetch_redhat_doc_http(url, http_client=mock_http)

    @pytest.mark.asyncio
    async def test_http_fallback_rewrites_html_segment_on_404(self):
        """Manifest /html/ URLs that 404 should retry without the segment."""
        article_html = (
            "<article><h1>Install containerized AAP</h1>"
            "<p>Prepared host steps.</p></article>"
        )
        rewritten = (
            "https://docs.redhat.com/en/documentation/"
            "red_hat_ansible_automation_platform/2.7/"
            "install-proc_installing_containerized_aap"
        )
        not_found = _html_response(
            "<html><h1>404: Page not found</h1></html>",
            url=self.AAP27_URL + "/index",
            status_code=404,
        )
        ok = _html_response(article_html, url=rewritten, status_code=200)

        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(side_effect=[not_found, ok])

        result = await fetch_redhat_doc_http(self.AAP27_URL, http_client=mock_http)

        assert result["title"] == "Install containerized AAP"
        assert "Prepared host steps" in result["content"]
        assert mock_http.get.await_count == 2
        second_url = mock_http.get.await_args_list[1].args[0]
        assert "/html/" not in second_url
        assert "install-proc_installing_containerized_aap" in second_url


class TestIsAuthFailure:
    """Typed HTTP 401 is the only auth trigger (Phase 1 of #300).

    Bare 403 (even with a WWW-Authenticate: Bearer challenge), other
    statuses, transport errors, and error *strings* must not acquire the
    auth-fallback behavior.
    """

    @staticmethod
    def _status_error(status_code: int, headers: dict | None = None) -> httpx.HTTPStatusError:
        request = httpx.Request("POST", "https://docs-mcp.api.redhat.com/mcp")
        response = httpx.Response(status_code, headers=headers or {}, request=request)
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            return exc
        raise AssertionError(f"HTTP {status_code} did not raise HTTPStatusError")

    def test_true_for_typed_401(self):
        assert _is_auth_failure(self._status_error(401))

    def test_false_for_bare_403(self):
        assert not _is_auth_failure(self._status_error(403))

    def test_false_for_challenged_403(self):
        """Deferred per plan: challenged-403 is NOT an auth trigger in Phase 1."""
        assert not _is_auth_failure(
            self._status_error(403, {"WWW-Authenticate": 'Bearer realm="docs"'})
        )

    @pytest.mark.parametrize("status", [400, 404, 429, 500, 503])
    def test_false_for_other_statuses(self, status):
        assert not _is_auth_failure(self._status_error(status))

    def test_false_for_transport_error(self):
        assert not _is_auth_failure(httpx.ConnectError("connection refused"))

    def test_false_for_timeout(self):
        assert not _is_auth_failure(httpx.ReadTimeout("timed out"))

    def test_false_for_string_only_auth_signal(self):
        """A string containing 401/needs_auth is not a typed auth signal."""
        assert not _is_auth_failure(AnsibleKnowError("HTTP 401 needs_auth"))

    def test_false_for_session_expiry_exhaustion(self):
        assert not _is_auth_failure(
            AnsibleKnowError("Red Hat Docs MCP fetch failed after 3 retries")
        )


class TestAuthFailureFallback:
    """MCP HTTP 401 → public-HTML fallback → GA-server guidance (#300)."""

    RH_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.7/html/"
        "install-proc_installing_containerized_aap"
    )
    ARTICLE_HTML = """
    <article>
      <h1>Install containerized Ansible Automation Platform</h1>
      <p>Run the install playbook after preparing the host.</p>
      <h2>Legal Notice</h2>
      <p>Copyright boilerplate.</p>
    </article>
    """
    REWRITTEN_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.7/"
        "install-proc_installing_containerized_aap"
    )

    @staticmethod
    def _nested_client_returning(
        status_code: int, **resp_kwargs,
    ) -> tuple[RedHatDocsClient, AsyncMock]:
        """Nested client whose initialize POST returns the given status.

        Returns ``(client, http_mock)`` so tests can assert POST counts on
        the underlying transport.
        """
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.post = AsyncMock(
            return_value=httpx.Response(
                status_code,
                text=resp_kwargs.get("text", ""),
                headers=resp_kwargs.get("headers", {}),
                request=httpx.Request("POST", "https://docs-mcp.api.redhat.com/mcp"),
            )
        )
        mock_http.aclose = AsyncMock()
        return RedHatDocsClient(http_client=mock_http), mock_http

    @pytest.mark.asyncio
    async def test_connect_401_falls_back_to_public_http(self):
        """Initialize returns 401 → one public-HTML fallback, full mocked flow."""
        nested, nested_http = self._nested_client_returning(401, text='{"error":"unauthorized"}')
        mock_get_client = AsyncMock(spec=httpx.AsyncClient)
        mock_get_client.get = AsyncMock(
            return_value=_html_response(self.ARTICLE_HTML, url=self.REWRITTEN_URL)
        )

        result = await fetch_redhat_doc(
            self.RH_URL, client=nested, http_client=mock_get_client,
        )

        assert set(result.keys()) == {"content", "title", "tokens", "source_url"}
        assert result["title"] == "Install containerized Ansible Automation Platform"
        assert "Run the install playbook" in result["content"]
        assert "Legal Notice" not in result["content"]
        assert result["tokens"] > 0
        assert result["source_url"] == self.REWRITTEN_URL
        # No MCP retry loop: exactly one POST (the initialize attempt).
        assert nested_http.post.await_count == 1
        # The public GET carried no auth/OAuth or session headers.
        get_kwargs = mock_get_client.get.await_args.kwargs
        sent_headers = get_kwargs.get("headers", {})
        assert "Authorization" not in sent_headers
        assert "mcp-session-id" not in sent_headers
        await nested.close()

    @pytest.mark.asyncio
    async def test_tool_call_401_mid_session_falls_back(self):
        """initialize/initialized succeed but tools/call returns 401 → fallback."""
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        unauthorized = httpx.Response(
            401,
            text="unauthorized",
            request=httpx.Request("POST", "https://docs-mcp.api.redhat.com/mcp"),
        )
        mock_http.post = AsyncMock(side_effect=[
            _make_init_response("session-1"),
            _make_notification_response("session-1"),
            unauthorized,
        ])
        mock_http.aclose = AsyncMock()
        mock_get_client = AsyncMock(spec=httpx.AsyncClient)
        mock_get_client.get = AsyncMock(
            return_value=_html_response(self.ARTICLE_HTML, url=self.RH_URL)
        )

        nested = RedHatDocsClient(http_client=mock_http)
        result = await fetch_redhat_doc(
            self.RH_URL, client=nested, http_client=mock_get_client,
        )

        assert result["title"] == "Install containerized Ansible Automation Platform"
        assert mock_http.post.await_count == 3  # init + notification + tools/call
        await nested.close()

    @pytest.mark.asyncio
    async def test_auth_fallback_propagates_url_max_tokens_and_http_client(self):
        """Fallback receives the original url, max_tokens, and injected client."""
        nested, _ = self._nested_client_returning(401)
        fallback_result = {
            "content": "# Guide\n\nBody.",
            "title": "Guide",
            "tokens": 3,
            "source_url": self.RH_URL,
        }
        injected = AsyncMock(spec=httpx.AsyncClient)
        with patch(
            "ansible_know.redhat_docs.fetch_redhat_doc_http",
            new_callable=AsyncMock,
            return_value=fallback_result,
        ) as mock_http:
            result = await fetch_redhat_doc(
                self.RH_URL, max_tokens=500, client=nested, http_client=injected,
            )

        assert result == fallback_result
        mock_http.assert_awaited_once_with(
            self.RH_URL, max_tokens=500, http_client=injected,
        )

    @pytest.mark.asyncio
    async def test_auth_fallback_forwards_max_tokens_to_public_doc(self):
        """Token-budget rejection still names max_tokens — never mislabeled auth."""
        # A real (mocked) HTML document large enough to exceed max_tokens=1.
        big_html = (
            "<article><h1>Long guide</h1><p>" + "word " * 500 + "</p></article>"
        )
        nested, _ = self._nested_client_returning(401)
        mock_get_client = AsyncMock(spec=httpx.AsyncClient)
        mock_get_client.get = AsyncMock(
            return_value=_html_response(big_html, url=self.RH_URL)
        )

        with pytest.raises(AnsibleKnowError) as excinfo:
            await fetch_redhat_doc(
                self.RH_URL, max_tokens=1, client=nested, http_client=mock_get_client,
            )

        msg = str(excinfo.value)
        assert "max_tokens=1" in msg
        assert "Fetch without max_tokens" in msg
        # Must not be mislabeled as an authentication failure.
        assert "401" not in msg
        assert "docs-mcp.api.redhat.com" not in msg

    @pytest.mark.asyncio
    async def test_auth_fallback_landing_page_error_unchanged(self):
        """A JSON landing page served over public HTTP keeps its finalization error."""
        landing_html = _html_response(
            '{"product": "Red Hat Ansible Automation Platform"}',
            url=self.RH_URL,
        )
        nested, _ = self._nested_client_returning(401)
        mock_get_client = AsyncMock(spec=httpx.AsyncClient)
        mock_get_client.get = AsyncMock(return_value=landing_html)

        with pytest.raises(AnsibleKnowError, match="landing page"):
            await fetch_redhat_doc(
                self.RH_URL, client=nested, http_client=mock_get_client,
            )

    @pytest.mark.asyncio
    async def test_both_paths_fail_http_403_gives_ga_guidance(self):
        """401 → public HTTP 403 → actionable GA guidance, no success log."""
        nested, _ = self._nested_client_returning(401)
        mock_get_client = AsyncMock(spec=httpx.AsyncClient)
        mock_get_client.get = AsyncMock(
            return_value=_html_response("<html><h1>denied</h1></html>",
                                        url=self.RH_URL, status_code=403)
        )

        with pytest.raises(AnsibleKnowError) as excinfo:
            await fetch_redhat_doc(
                self.RH_URL, client=nested, http_client=mock_get_client,
            )

        msg = str(excinfo.value)
        assert "401" in msg
        assert "HTTP 403" in msg
        assert "https://docs-mcp.api.redhat.com/mcp" in msg
        assert "opencode mcp add redhat-docs" in msg
        assert "does not authenticate" in msg
        assert "search_docs" in msg

    @pytest.mark.asyncio
    async def test_both_paths_fail_connection_error_gives_ga_guidance(self):
        """Connection/timeout failure of the fallback yields type-safe guidance."""
        nested, _ = self._nested_client_returning(401)
        mock_get_client = AsyncMock(spec=httpx.AsyncClient)
        mock_get_client.get = AsyncMock(side_effect=httpx.ConnectError("refused"))

        with pytest.raises(AnsibleKnowError) as excinfo:
            await fetch_redhat_doc(
                self.RH_URL, client=nested, http_client=mock_get_client,
            )

        msg = str(excinfo.value)
        assert "ConnectError" in msg
        assert "https://docs-mcp.api.redhat.com/mcp" in msg
        # Raw exception text must not leak into the guidance.
        assert "refused" not in msg

    @pytest.mark.asyncio
    async def test_unexpected_exception_propagates(self):
        """Programming errors are not converted into auth-required errors."""
        nested = AsyncMock()
        nested.fetch = AsyncMock(side_effect=TypeError("boom"))

        with pytest.raises(TypeError, match="boom"):
            await fetch_redhat_doc(self.RH_URL, client=nested)

    @pytest.mark.asyncio
    async def test_upstream_secret_material_never_leaks(self, caplog):
        """Sentinels in headers, bodies, and the endpoint override never surface.

        Every sentinel is seeded into a location the failing fetch can
        actually carry: the 401 response body, a response header, the
        ``mcp-session-id`` header, the *request URL query* attached to the
        response (which ``raise_for_status`` embeds in the raised
        ``HTTPStatusError`` message), the configured endpoint override, and
        the fallback's transport-error message (which the guidance
        composer receives).
        """
        import logging

        sentinel_header = "SENTINEL-HEADER-VALUE"
        sentinel_body = "SENTINEL-BODY-VALUE"
        sentinel_session = "SENTINEL-SESSION-ID"
        sentinel_query = "SENTINEL-QUERY-VALUE"
        # Seed the *fallback* failure too: the guidance composer receives
        # this transport error, so a mutation embedding its raw text must
        # be caught here as well.
        sentinel_fallback = "SENTINEL-FALLBACK-VALUE"
        leaked_request_url = (
            f"https://docs-mcp.api.redhat.com/mcp?key={sentinel_query}"
        )
        sentinels = (sentinel_header, sentinel_body, sentinel_session,
                     sentinel_query, sentinel_fallback)

        nested = RedHatDocsClient(
            mcp_url=leaked_request_url,
            http_client=AsyncMock(spec=httpx.AsyncClient),
        )
        mock_get_client = AsyncMock(spec=httpx.AsyncClient)
        mock_get_client.get = AsyncMock(
            side_effect=httpx.ConnectError(
                f"connection refused: {sentinel_fallback}"
            )
        )

        # Phase 1 — prove the sentinels genuinely sit in leak-capable
        # inputs: the raw fetch raises an HTTPStatusError whose message
        # embeds the request URL (and thus the query sentinel).
        nested._http_client.post = AsyncMock(
            return_value=httpx.Response(
                401,
                text=f'{{"error":"{sentinel_body}"}}',
                headers={
                    "mcp-session-id": sentinel_session,
                    "x-upstream-hint": sentinel_header,
                },
                request=httpx.Request("POST", leaked_request_url),
            )
        )
        with pytest.raises(httpx.HTTPStatusError) as raw_exc:
            await nested.fetch(self.RH_URL)
        assert sentinel_query in str(raw_exc.value)

        # Phase 2 — the full fallback path must not surface any of them.
        nested._http_client.post = AsyncMock(
            return_value=httpx.Response(
                401,
                text=f'{{"error":"{sentinel_body}"}}',
                headers={
                    "mcp-session-id": sentinel_session,
                    "x-upstream-hint": sentinel_header,
                },
                request=httpx.Request("POST", leaked_request_url),
            )
        )
        with caplog.at_level(logging.DEBUG, logger="ansible_know"):
            with pytest.raises(AnsibleKnowError) as excinfo:
                await fetch_redhat_doc(
                    self.RH_URL, client=nested, http_client=mock_get_client,
                )

        for sentinel in sentinels:
            assert sentinel not in str(excinfo.value)
            assert sentinel not in caplog.text
        # The transport failure is still identifiable by type, without its text.
        assert "ConnectError" in str(excinfo.value)
        await nested.close()

    @pytest.mark.asyncio
    async def test_attempt_logged_before_success(self, caplog):
        """INFO attempt names public HTTP + GA guidance; success only after return."""
        import logging

        nested, _ = self._nested_client_returning(401)
        mock_get_client = AsyncMock(spec=httpx.AsyncClient)
        mock_get_client.get = AsyncMock(
            return_value=_html_response(self.ARTICLE_HTML, url=self.RH_URL)
        )

        with caplog.at_level(logging.INFO, logger="ansible_know"):
            result = await fetch_redhat_doc(
                self.RH_URL, client=nested, http_client=mock_get_client,
            )

        assert result["title"] == "Install containerized Ansible Automation Platform"
        messages = [r.getMessage() for r in caplog.records]
        attempts = [m for m in messages if "401" in m and "attempting" in m]
        # 'served via' is unique to the success/provenance record — the
        # attempt message deliberately never claims the fetch succeeded.
        successes = [m for m in messages if "served via" in m]
        assert len(attempts) == 1
        assert any("public" in m.lower() for m in attempts)
        assert any("README" in m or "GA" in m for m in attempts)
        assert not any("success" in m.lower() or "served via" in m
                       for m in attempts)
        assert len(successes) == 1, "expected exactly one success record"
        assert any("docs.redhat.com" in m for m in successes)
        # The success record must come after the attempt record.
        assert messages.index(successes[0]) > messages.index(attempts[0])

    @pytest.mark.asyncio
    async def test_no_success_log_when_fallback_fails(self, caplog):
        import logging

        nested, _ = self._nested_client_returning(401)
        mock_get_client = AsyncMock(spec=httpx.AsyncClient)
        mock_get_client.get = AsyncMock(
            return_value=_html_response("<html>denied</html>",
                                        url=self.RH_URL, status_code=403)
        )

        with caplog.at_level(logging.INFO, logger="ansible_know"):
            with pytest.raises(AnsibleKnowError):
                await fetch_redhat_doc(
                    self.RH_URL, client=nested, http_client=mock_get_client,
                )

        assert not any("served via" in r.getMessage().lower()
                       for r in caplog.records)

    @pytest.mark.asyncio
    async def test_url_rejection_warning_remains(self, caplog):
        """Existing URL-rejection fallback warning is unchanged."""
        import logging

        nested = AsyncMock()
        nested.fetch = AsyncMock(
            side_effect=AnsibleKnowError(
                "MCP tool redhat_docs_fetch error: "
                "Not a valid Red Hat Documentation link"
            )
        )
        fallback_result = {
            "content": "# Guide\n\nBody.",
            "title": "Guide",
            "tokens": 3,
            "source_url": self.RH_URL,
        }
        with caplog.at_level(logging.INFO, logger="ansible_know"):
            with patch(
                "ansible_know.redhat_docs.fetch_redhat_doc_http",
                new_callable=AsyncMock,
                return_value=fallback_result,
            ):
                result = await fetch_redhat_doc(self.RH_URL, client=nested)

        assert result == fallback_result
        assert any(
            "URL validation" in r.getMessage() or "rejected URL" in r.getMessage()
            for r in caplog.records
        )


class TestCallToolIsError:
    """MCP tool isError responses should raise AnsibleKnowError."""

    @pytest.mark.asyncio
    async def test_is_error_raises(self):
        error_result = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "result": {
                "isError": True,
                "content": [
                    {"type": "text", "text": "Not a valid Red Hat Documentation link"},
                ],
            },
        }
        sse = httpx.Response(
            200,
            text=f"data: {json.dumps(error_result)}\n\n",
            headers={"content-type": "text/event-stream", "mcp-session-id": "s"},
            request=httpx.Request("POST", "https://docs-mcp.api.redhat.com/mcp"),
        )
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.post = AsyncMock(side_effect=[
            _make_init_response(),
            _make_notification_response(),
            sse,
        ])
        mock_client.aclose = AsyncMock()

        client = RedHatDocsClient(http_client=mock_client)

        with pytest.raises(AnsibleKnowError, match="Not a valid Red Hat Documentation link"):
            await client.fetch(
                "https://docs.redhat.com/en/documentation/"
                "red_hat_ansible_automation_platform/2.7/html/"
                "install-proc_installing_containerized_aap"
            )
        await client.close()
