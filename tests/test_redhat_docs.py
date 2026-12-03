"""Unit tests for the docs.redhat.com public-HTTP fetch path (mocked httpx).

The nested Red Hat Documentation MCP client was removed (#301): Red Hat
documentation pages are fetched directly over unauthenticated public HTTP,
and retrieval failures carry credential-safe GA-server guidance.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx
import pytest

from ansible_know.errors import AnsibleKnowError
from ansible_know.redhat_docs import (
    GA_SERVER_HINT,
    fetch_redhat_doc,
    fetch_redhat_doc_http,
    html_to_markdown,
)
from ansible_know.text_utils import (
    _format_markdown_link,
    clean_redhat_markdown,
)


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


class TestFetchRedhatDocHttp:
    """Public-HTTP fetch of docs.redhat.com pages (no MCP, no client)."""

    AAP25_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.5/html-single/release_notes"
    )
    AAP27_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.7/html/"
        "install-proc_installing_containerized_aap"
    )
    REWRITTEN_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.7/"
        "install-proc_installing_containerized_aap"
    )
    ARTICLE_HTML = """
    <article>
      <h1>Install containerized Ansible Automation Platform</h1>
      <p>Run the install playbook after preparing the host.</p>
      <h2>Legal Notice</h2>
      <p>Copyright boilerplate.</p>
      <h2>Procedure</h2>
      <p>Real steps here.</p>
    </article>
    """

    @pytest.mark.asyncio
    async def test_success_returns_markdown_without_auth_headers(self):
        """Full mocked flow: article HTML → FetchDocResult; no auth headers sent."""
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=_html_response(self.ARTICLE_HTML, url=self.REWRITTEN_URL),
        )

        result = await fetch_redhat_doc_http(self.AAP27_URL, http_client=mock_http)

        assert set(result.keys()) == {"content", "title", "tokens", "source_url"}
        assert result["title"] == "Install containerized Ansible Automation Platform"
        assert "Real steps here" in result["content"]
        assert "Legal Notice" not in result["content"]
        assert "Copyright boilerplate" not in result["content"]
        assert result["tokens"] > 0
        assert result["source_url"] == self.REWRITTEN_URL
        # The public GET carried no auth/OAuth or session headers.
        sent_headers = mock_http.get.await_args.kwargs.get("headers", {})
        assert "Authorization" not in sent_headers
        assert "mcp-session-id" not in sent_headers

    @pytest.mark.asyncio
    async def test_rejects_redirect_off_docs_redhat(self):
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
    async def test_off_domain_redirect_is_policy_error_not_ga_guidance(self):
        """The public entry point keeps the typed policy rejection (#301).

        Refusing a redirect off docs.redhat.com is deliberate policy, not a
        retrieval failure — it must NOT be wrapped in GA-server guidance.
        """
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=httpx.Response(
                200,
                text="<html><article><h1>Nope</h1></article></html>",
                headers={"content-type": "text/html"},
                request=httpx.Request("GET", "https://evil.example/doc"),
            )
        )

        with pytest.raises(AnsibleKnowError, match="unexpected domain") as excinfo:
            await fetch_redhat_doc(self.AAP27_URL, http_client=mock_http)

        msg = str(excinfo.value)
        assert "Connect the GA MCP server" not in msg
        assert "docs-mcp.api.redhat.com/mcp" not in msg

    @pytest.mark.asyncio
    async def test_revalidates_url_before_get(self):
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock()

        with pytest.raises(AnsibleKnowError, match="docs.redhat.com|docs.ansible.com"):
            await fetch_redhat_doc_http(
                "https://evil.example/doc", http_client=mock_http,
            )
        mock_http.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejects_ansible_com_url(self):
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock()

        with pytest.raises(AnsibleKnowError, match="docs.redhat.com"):
            await fetch_redhat_doc_http(
                "https://docs.ansible.com/projects/ansible/latest/",
                http_client=mock_http,
            )
        mock_http.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_soft_404_rewrites_html_segment(self):
        """HTTP 200 soft-404 on /html/ must retry rewritten slug (AAP 2.7)."""
        soft_404 = _html_response(
            "<html><head><title>Page not found | Red Hat Documentation</title></head>"
            "<main><h1>404: Page not found</h1></main></html>",
            url=self.AAP27_URL + "/index",
            status_code=200,
        )
        ok = _html_response(
            "<article><h1>Install containerized AAP</h1>"
            "<p>Prepared host steps.</p></article>",
            url=self.REWRITTEN_URL,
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
    async def test_rejects_soft_404_without_alternate(self):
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
    async def test_rejects_soft_404_with_leading_img_alt(self):
        """RH soft-404 pages often emit img alt text before the 404 H1."""
        url = self.REWRITTEN_URL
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
    async def test_rewrites_html_segment_on_404(self):
        """Manifest /html/ URLs that 404 should retry without the segment."""
        not_found = _html_response(
            "<html><h1>404: Page not found</h1></html>",
            url=self.AAP27_URL + "/index",
            status_code=404,
        )
        ok = _html_response(
            "<article><h1>Install containerized AAP</h1>"
            "<p>Prepared host steps.</p></article>",
            url=self.REWRITTEN_URL,
            status_code=200,
        )

        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(side_effect=[not_found, ok])

        result = await fetch_redhat_doc_http(self.AAP27_URL, http_client=mock_http)

        assert result["title"] == "Install containerized AAP"
        assert "Prepared host steps" in result["content"]
        assert mock_http.get.await_count == 2
        second_url = mock_http.get.await_args_list[1].args[0]
        assert "/html/" not in second_url
        assert "install-proc_installing_containerized_aap" in second_url

    @pytest.mark.asyncio
    async def test_rejects_oversized_response(self):
        big = "x" * (5_000_000 + 1)
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=_html_response(big, url=self.AAP27_URL)
        )

        with pytest.raises(AnsibleKnowError, match="too large"):
            await fetch_redhat_doc_http(self.AAP27_URL, http_client=mock_http)

    @pytest.mark.asyncio
    async def test_rejects_non_html_content_type(self):
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=httpx.Response(
                200,
                text="plain text, not html",
                headers={"content-type": "text/plain"},
                request=httpx.Request("GET", self.AAP27_URL),
            )
        )

        with pytest.raises(AnsibleKnowError, match="Expected HTML"):
            await fetch_redhat_doc_http(self.AAP27_URL, http_client=mock_http)


class TestFetchRedhatDoc:
    """Public entry point: direct public HTTP fetch + credential-safe GA guidance.

    There is no nested MCP client and no client argument (#301): retrieval
    failures translate into fixed-text GA-server guidance — exception type
    name and bounded HTTP status only, never raw upstream text.
    """

    RH_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.7/html/"
        "install-proc_installing_containerized_aap"
    )
    REWRITTEN_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.7/"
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

    @pytest.mark.asyncio
    async def test_success_passes_through_without_client_argument(self):
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=_html_response(self.ARTICLE_HTML, url=self.REWRITTEN_URL)
        )

        result = await fetch_redhat_doc(self.RH_URL, http_client=mock_http)

        assert result["title"] == "Install containerized Ansible Automation Platform"
        assert "Run the install playbook" in result["content"]

    @pytest.mark.asyncio
    async def test_forwards_max_tokens_and_http_client(self):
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
                self.RH_URL, max_tokens=500, http_client=injected,
            )

        assert result == fallback_result
        mock_http.assert_awaited_once_with(
            self.RH_URL, max_tokens=500, http_client=injected,
        )

    @pytest.mark.asyncio
    async def test_http_403_gives_ga_guidance(self):
        """Public HTTP 403 → actionable GA guidance, credential-safe."""
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=_html_response("<html><h1>denied</h1></html>",
                                        url=self.RH_URL, status_code=403)
        )

        with pytest.raises(AnsibleKnowError) as excinfo:
            await fetch_redhat_doc(self.RH_URL, http_client=mock_http)

        msg = str(excinfo.value)
        assert "HTTP 403" in msg
        assert "Could not retrieve the docs.redhat.com page" in msg
        assert "https://docs-mcp.api.redhat.com/mcp" in msg
        assert "opencode mcp add redhat-docs" in msg
        assert "search_docs" in msg
        # No stale nested-client references remain.
        assert "401" not in msg
        assert "nested client" not in msg

    @pytest.mark.asyncio
    async def test_connection_error_gives_ga_guidance(self):
        """Connection/timeout failure yields type-safe guidance, no raw text."""
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(side_effect=httpx.ConnectError("refused"))

        with pytest.raises(AnsibleKnowError) as excinfo:
            await fetch_redhat_doc(self.RH_URL, http_client=mock_http)

        msg = str(excinfo.value)
        assert "ConnectError" in msg
        assert "https://docs-mcp.api.redhat.com/mcp" in msg
        # Raw exception text must not leak into the guidance.
        assert "refused" not in msg

    @pytest.mark.asyncio
    async def test_url_validation_errors_keep_their_own_message(self):
        """URL-rejection semantics are unchanged — no GA guidance attached."""
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock()

        for bad in ("https://evil.example/doc",
                    "https://docs.ansible.com/projects/ansible/latest/"):
            with pytest.raises(AnsibleKnowError) as excinfo:
                await fetch_redhat_doc(bad, http_client=mock_http)
            assert "Connect the GA MCP server" not in str(excinfo.value)
        mock_http.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_max_tokens_error_unchanged(self):
        """Token-budget rejection names max_tokens — never mislabeled retrieval."""
        big_html = (
            "<article><h1>Long guide</h1><p>" + "word " * 500 + "</p></article>"
        )
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=_html_response(big_html, url=self.RH_URL)
        )

        with pytest.raises(AnsibleKnowError) as excinfo:
            await fetch_redhat_doc(self.RH_URL, max_tokens=1, http_client=mock_http)

        msg = str(excinfo.value)
        assert "max_tokens=1" in msg
        assert "Fetch without max_tokens" in msg
        assert "Connect the GA MCP server" not in msg

    @pytest.mark.asyncio
    async def test_landing_page_error_unchanged(self):
        """A JSON landing page keeps its finalization error (no GA guidance)."""
        landing_html = _html_response(
            '{"product": "Red Hat Ansible Automation Platform"}',
            url=self.RH_URL,
        )
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(return_value=landing_html)

        with pytest.raises(AnsibleKnowError, match="landing page"):
            await fetch_redhat_doc(self.RH_URL, http_client=mock_http)

    @pytest.mark.asyncio
    async def test_unexpected_exception_propagates(self):
        """Programming errors are not converted into GA-guidance errors."""
        with patch(
            "ansible_know.redhat_docs.fetch_redhat_doc_http",
            new_callable=AsyncMock,
            side_effect=TypeError("boom"),
        ):
            with pytest.raises(TypeError, match="boom"):
                await fetch_redhat_doc(self.RH_URL)

    @pytest.mark.asyncio
    async def test_upstream_secret_material_never_leaks(self, caplog):
        """Sentinels in response body/headers/URL query never reach guidance/logs.

        Every sentinel is seeded into a location the failing fetch can
        actually carry: the 403 response body, a response header, and the
        *request URL query* attached to the response (which
        ``raise_for_status`` embeds in the raised ``HTTPStatusError``
        message). The seeded response itself drives the failure path.
        """
        import logging

        sentinel_header = "SENTINEL-HEADER-VALUE"
        sentinel_body = "SENTINEL-BODY-VALUE"
        sentinel_query = "SENTINEL-QUERY-VALUE"
        sentinel_fallback = "SENTINEL-FALLBACK-VALUE"
        fetched_url = f"{self.RH_URL}?key={sentinel_query}"
        sentinels = (sentinel_header, sentinel_body, sentinel_query,
                     sentinel_fallback)

        # Phase 1 — prove the sentinels genuinely sit in leak-capable
        # inputs: the status check raises an HTTPStatusError whose message
        # embeds the request URL (and thus the query sentinel).
        status_resp = httpx.Response(
            403,
            text=f"denied {sentinel_body}",
            headers={"x-upstream-hint": sentinel_header},
            request=httpx.Request("GET", fetched_url),
        )
        with pytest.raises(httpx.HTTPStatusError) as raw_exc:
            status_resp.raise_for_status()
        assert sentinel_query in str(raw_exc.value)

        # Phase 2 — the *same sentinel-bearing response* is what the public
        # fetch receives: HTTP 403 → raise_for_status → retrieval error →
        # guidance. The query sentinel also rides the fetched URL itself,
        # which the retrieval-error message embeds before guidance strips it.
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            side_effect=httpx.ConnectError(
                f"connection refused: {sentinel_fallback}"
            )
        )

        with caplog.at_level(logging.DEBUG, logger="ansible_know"):
            # Transport path: ConnectError carrying the fallback sentinel.
            with pytest.raises(AnsibleKnowError) as transport_excinfo:
                await fetch_redhat_doc(self.RH_URL, http_client=mock_http)

            # Status path: the sentinel-bearing 403 response, fetched via a
            # URL that itself carries the query sentinel.
            status_mock = AsyncMock(spec=httpx.AsyncClient)
            status_mock.get = AsyncMock(return_value=status_resp)
            with pytest.raises(AnsibleKnowError) as status_excinfo:
                await fetch_redhat_doc(fetched_url, http_client=status_mock)

        # Guidance may contain the bounded status and exception type —
        # nothing else from upstream: not the body, headers, query, or
        # raw exception text.
        for sentinel in sentinels:
            assert sentinel not in str(transport_excinfo.value)
            assert sentinel not in str(status_excinfo.value)
            assert sentinel not in caplog.text
        # The transport failure is still identifiable by type, without its text.
        assert "ConnectError" in str(transport_excinfo.value)
        # The status failure cites the bounded code, not the response text.
        assert "HTTP 403" in str(status_excinfo.value)

    @pytest.mark.asyncio
    async def test_status_error_text_from_response_never_leaks(self, caplog):
        """Sentinels reaching raise_for_status *and* the fetched URL are stripped."""
        import logging

        sentinel_body = "SENTINEL-STATUS-BODY"
        sentinel_query = "SENTINEL-STATUS-QUERY"
        # The query sentinel rides the fetched URL: raise_for_status embeds
        # that request URL, and the retrieval-error message embeds the
        # fetched url — both before guidance is composed from status alone.
        fetched_url = f"{self.RH_URL}?token={sentinel_query}"
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=httpx.Response(
                500,
                text=f"upstream error: {sentinel_body}",
                headers={"content-type": "text/html"},
                request=httpx.Request("GET", fetched_url),
            )
        )

        with caplog.at_level(logging.DEBUG, logger="ansible_know"):
            with pytest.raises(AnsibleKnowError) as excinfo:
                await fetch_redhat_doc(fetched_url, http_client=mock_http)

        msg = str(excinfo.value)
        assert "HTTP 500" in msg
        for sentinel in (sentinel_body, sentinel_query):
            assert sentinel not in msg
            assert sentinel not in caplog.text
        # Status is bounded: it comes from the response code, not the text.
        assert isinstance(GA_SERVER_HINT, str)
        assert "SENTINEL" not in GA_SERVER_HINT
