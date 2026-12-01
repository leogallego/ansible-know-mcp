"""Tests for ansible_know.manifest_builder."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ansible_know.manifest_builder import _fetch_page_metadata, fetch_sitemap_urls, filter_guide_pages


class TestFilterGuidePages:
    def test_keeps_guide_pages(self):
        entries = [
            {"name": "playbook_guide/playbooks_intro", "display_name": "Intro"},
            {"name": "inventory_guide/intro_inventory", "display_name": "Inventory"},
        ]
        prefixes = {"playbook_guide", "inventory_guide"}
        result = filter_guide_pages(entries, prefixes)
        assert len(result) == 2

    def test_excludes_collections(self):
        entries = [
            {"name": "playbook_guide/intro", "display_name": "Intro"},
            {"name": "collections/ansible/builtin/copy_module", "display_name": "copy"},
        ]
        prefixes = {"playbook_guide"}
        result = filter_guide_pages(entries, prefixes)
        assert len(result) == 1
        assert result[0]["name"] == "playbook_guide/intro"

    def test_excludes_top_level(self):
        entries = [
            {"name": "index", "display_name": "Home"},
            {"name": "playbook_guide/intro", "display_name": "Intro"},
        ]
        prefixes = {"playbook_guide"}
        result = filter_guide_pages(entries, prefixes)
        assert len(result) == 1

    def test_empty_entries(self):
        assert filter_guide_pages([], {"playbook_guide"}) == []


pytest.importorskip("defusedxml", reason="defusedxml is a [build] optional dependency")


class TestFetchSitemapUrlsBoundary:
    @pytest.mark.asyncio
    async def test_rejects_partial_prefix_match(self):
        """URLs where prefix is a substring but not a path-prefix must be excluded."""
        sitemap_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
          <url><loc>https://docs.ansible.com/projects/lint/rules/</loc></url>
          <url><loc>https://docs.ansible.com/projects/lint-extra/page</loc></url>
          <url><loc>https://docs.ansible.com/projects/linter/config</loc></url>
        </urlset>"""

        mock_resp = MagicMock()
        mock_resp.text = sitemap_xml
        mock_resp.raise_for_status = MagicMock()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)

        with patch("ansible_know.manifest_builder.httpx.AsyncClient", return_value=mock_client):
            urls = await fetch_sitemap_urls(
                "https://docs.ansible.com/ansible-sitemap.xml",
                "/projects/lint",
            )

        assert len(urls) == 1
        assert "/lint/rules/" in urls[0]


class TestFetchPageMetadataSummary:
    @pytest.mark.asyncio
    async def test_single_line_content_extracts_summary(self):
        """Single-line markdown must still extract a summary."""
        markdown = "# Title\nIntroduction paragraph. More text follows here."
        mock_resp = MagicMock()
        mock_resp.text = markdown
        mock_resp.headers = {"content-type": "text/markdown", "x-markdown-tokens": "50"}
        mock_resp.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        result = await _fetch_page_metadata("https://example.com/page", mock_client)
        assert result["summary"] != ""
        assert "Introduction" in result["summary"]

    @pytest.mark.asyncio
    async def test_multi_paragraph_extracts_first_sentence(self):
        """Multi-paragraph content extracts from the first body paragraph."""
        markdown = "# Title\n\nFirst paragraph sentence. Second sentence.\n\nAnother paragraph."
        mock_resp = MagicMock()
        mock_resp.text = markdown
        mock_resp.headers = {"content-type": "text/markdown", "x-markdown-tokens": "50"}
        mock_resp.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        result = await _fetch_page_metadata("https://example.com/page", mock_client)
        assert "First paragraph sentence." in result["summary"]

    @pytest.mark.asyncio
    async def test_no_period_uses_truncation(self):
        """Content without a period-space uses first 200 chars as summary."""
        markdown = "# Title\n\nA long paragraph without any sentence endings"
        mock_resp = MagicMock()
        mock_resp.text = markdown
        mock_resp.headers = {"content-type": "text/markdown", "x-markdown-tokens": "50"}
        mock_resp.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        result = await _fetch_page_metadata("https://example.com/page", mock_client)
        assert "long paragraph" in result["summary"]


pytest.importorskip("sphobjinv", reason="sphobjinv is a [build] optional dependency")
pytest.importorskip("defusedxml")

import httpx  # noqa: E402
import sphobjinv as soi  # noqa: E402

from ansible_know.config import USER_AGENT  # noqa: E402
from ansible_know.errors import AnsibleKnowError  # noqa: E402
from ansible_know.manifest_builder import (  # noqa: E402
    build_ansible_core_manifest,
    build_ecosystem_manifest,
    fetch_objects_inv,
)


def _make_objects_inv() -> bytes:
    """Build a minimal valid compressed objects.inv with one std:doc entry."""
    obj = soi.DataObjStr(
        name="playbook_guide/playbooks_intro",
        domain="std",
        role="doc",
        priority="1",
        uri="playbook_guide/playbooks_intro.html",
        dispname="-",
    )
    inv = soi.Inventory()
    inv.objects = [obj]
    return soi.compress(inv.data_file())


def _client_with(responses, requests_log):
    """Real AsyncClient on a MockTransport handing out canned responses."""
    def handler(request: httpx.Request) -> httpx.Response:
        requests_log.append(request)
        idx = min(len(requests_log) - 1, len(responses) - 1)
        resp = responses[idx]
        if isinstance(resp, BaseException):
            raise resp
        return resp

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=30.0)


class TestBuilderRetry:
    """#284: bounded retries/backoff with Retry-After and honest User-Agent."""

    @pytest.mark.asyncio
    async def test_objects_inv_retries_429_then_succeeds(self, monkeypatch):
        responses = [
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(200, content=_make_objects_inv()),
        ]
        requests_log = []
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        monkeypatch.setattr("ansible_know.retry.asyncio.sleep", fake_sleep)
        async with _client_with(responses, requests_log) as client:
            entries = await fetch_objects_inv(
                "https://docs.ansible.com/projects/ansible/latest/objects.inv",
                client=client,
            )

        assert len(requests_log) == 2, "429 must be retried once and succeed"
        assert [e["name"] for e in entries] == ["playbook_guide/playbooks_intro"]
        assert sleeps and sleeps[0] == 7.0, "Retry-After: 7 must be honored"

    @pytest.mark.asyncio
    async def test_objects_inv_terminal_after_bounded_attempts(self, monkeypatch):
        responses = [httpx.Response(429, headers={"Retry-After": "7"})]
        requests_log = []
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        monkeypatch.setattr("ansible_know.retry.asyncio.sleep", fake_sleep)
        async with _client_with(responses, requests_log) as client:
            with pytest.raises(AnsibleKnowError, match="objects.inv"):
                await fetch_objects_inv(
                    "https://docs.ansible.com/projects/ansible/latest/objects.inv",
                    client=client,
                )

        assert len(requests_log) == 3, (
            "attempts must be bounded at exactly 3 (literal, not the "
            "imported constant, so constant mutations are caught)"
        )
        # Every attempt must carry the honest User-Agent (a mutation
        # sending it only on the first attempt must be caught).
        for i, request in enumerate(requests_log):
            assert request.headers["user-agent"] == USER_AGENT, f"attempt {i}"
        assert sleeps == [7.0, 7.0], (
            "Retry-After header must be honored on every retry attempt"
        )

    @pytest.mark.asyncio
    async def test_objects_inv_no_retry_on_404(self, monkeypatch):
        responses = [httpx.Response(404)]
        requests_log = []

        async def fake_sleep(delay):
            pass

        monkeypatch.setattr("ansible_know.retry.asyncio.sleep", fake_sleep)
        async with _client_with(responses, requests_log) as client:
            with pytest.raises(AnsibleKnowError, match="after 1 attempt"):
                await fetch_objects_inv(
                    "https://docs.ansible.com/projects/ansible/latest/objects.inv",
                    client=client,
                )

        assert len(requests_log) == 1, "non-retryable status must fail immediately"

    @pytest.mark.asyncio
    async def test_objects_inv_sends_honest_user_agent(self):
        responses = [httpx.Response(200, content=_make_objects_inv())]
        requests_log = []
        async with _client_with(responses, requests_log) as client:
            await fetch_objects_inv(
                "https://docs.ansible.com/projects/ansible/latest/objects.inv",
                client=client,
            )
        assert requests_log[0].headers["user-agent"] == USER_AGENT

    @pytest.mark.asyncio
    async def test_sitemap_retries_500_then_succeeds(self, monkeypatch):
        sitemap_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            "<url><loc>https://docs.ansible.com/projects/lint/rules/</loc></url>"
            "</urlset>"
        )
        responses = [
            httpx.Response(500),
            httpx.Response(200, text=sitemap_xml),
        ]
        requests_log = []

        async def fake_sleep(delay):
            pass

        monkeypatch.setattr("ansible_know.retry.asyncio.sleep", fake_sleep)
        async with _client_with(responses, requests_log) as client:
            urls = await fetch_sitemap_urls(
                "https://docs.ansible.com/ansible-sitemap.xml",
                "/projects/lint",
                client=client,
            )

        assert len(requests_log) == 2, "500 must be retried once and succeed"
        assert len(urls) == 1

    @pytest.mark.asyncio
    async def test_transport_error_retries_then_raises(self, monkeypatch):
        responses = [httpx.ConnectError("connection reset")]
        requests_log = []
        sleeps = []

        async def fake_sleep(delay):
            sleeps.append(delay)

        monkeypatch.setattr("ansible_know.retry.asyncio.sleep", fake_sleep)
        async with _client_with(responses, requests_log) as client:
            with pytest.raises(AnsibleKnowError):
                await fetch_objects_inv(
                    "https://docs.ansible.com/projects/ansible/latest/objects.inv",
                    client=client,
                )

        assert len(requests_log) == 3
        assert sleeps == [1.0, 2.0], (
            "transport errors must back off exponentially (1s, 2s)"
        )


class TestDegradedBuildGuards:
    """#284: mass page-fetch failure must abort, not ship a hollow manifest."""

    @pytest.mark.asyncio
    async def test_ecosystem_mass_page_failure_raises(self, monkeypatch):
        urls = [
            "https://docs.ansible.com/projects/lint/a/",
            "https://docs.ansible.com/projects/lint/b/",
            "https://docs.ansible.com/projects/lint/c/",
        ]

        async def fake_sitemap(*a, **kw):
            return urls

        async def empty_meta(url, client):
            return {}

        monkeypatch.setattr("ansible_know.manifest_builder.fetch_sitemap_urls", fake_sitemap)
        monkeypatch.setattr("ansible_know.manifest_builder._fetch_page_metadata", empty_meta)

        with pytest.raises(AnsibleKnowError, match="refusing to write a degraded"):
            await build_ecosystem_manifest("lint")

    @pytest.mark.asyncio
    async def test_ecosystem_partial_failures_tolerated(self, monkeypatch):
        urls = [
            "https://docs.ansible.com/projects/lint/a/",
            "https://docs.ansible.com/projects/lint/b/",
            "https://docs.ansible.com/projects/lint/c/",
            "https://docs.ansible.com/projects/lint/d/",
        ]

        async def fake_sitemap(*a, **kw):
            return urls

        calls = []

        async def some_fail_meta(url, client):
            calls.append(url)
            if len(calls) == 1:
                return {}  # 1 of 4 fails — tolerated
            return {"title": f"Title {len(calls)}", "summary": "s", "lines": 1, "tokens": 1}

        monkeypatch.setattr("ansible_know.manifest_builder.fetch_sitemap_urls", fake_sitemap)
        monkeypatch.setattr("ansible_know.manifest_builder._fetch_page_metadata", some_fail_meta)

        manifest = await build_ecosystem_manifest("lint")
        assert len(manifest["files"]) == 4

    @pytest.mark.asyncio
    async def test_core_mass_page_failure_raises(self, monkeypatch):
        entries = [
            {"name": f"playbook_guide/page{i}", "display_name": f"Page {i}",
             "uri": f"playbook_guide/page{i}.html"}
            for i in range(4)
        ]

        async def fake_inv(url, client=None):
            return entries

        async def empty_meta(url, client):
            return {}

        monkeypatch.setattr("ansible_know.manifest_builder.fetch_objects_inv", fake_inv)
        monkeypatch.setattr("ansible_know.manifest_builder._fetch_page_metadata", empty_meta)
        monkeypatch.setattr(
            "ansible_know.manifest_builder.CORE_PAGES",
            {"ansible": [f"playbook_guide/page{i}.html" for i in range(4)]},
        )

        with pytest.raises(AnsibleKnowError, match="refusing to write a degraded"):
            await build_ansible_core_manifest()

    @pytest.mark.asyncio
    async def test_core_ratio_counts_only_attempted_fetches(self, monkeypatch):
        # Mixed inventory: 2 of 4 entries are CORE_PAGES. Both attempted
        # fetches fail. The ratio must be failures/attempted (2/2 = 1.0,
        # aborts) — not failures/all-entries (2/4 = 0.5, which would
        # survive a degraded build). The non-core entries carry
        # legitimate empty metadata (no fetch attempted).
        entries = [
            {"name": f"playbook_guide/page{i}", "display_name": f"Page {i}",
             "uri": f"playbook_guide/page{i}.html"}
            for i in range(2)
        ] + [
            # Non-core entries must survive filter_guide_pages (real
            # guide prefix) while staying outside CORE_PAGES, so they
            # land in files without a fetch attempt.
            {"name": f"dev_guide/page{i}", "display_name": f"Ref {i}",
             "uri": f"dev_guide/page{i}.html"}
            for i in range(2)
        ]

        async def fake_inv(url, client=None):
            return entries

        async def empty_meta(url, client):
            return {}

        monkeypatch.setattr("ansible_know.manifest_builder.fetch_objects_inv", fake_inv)
        monkeypatch.setattr("ansible_know.manifest_builder._fetch_page_metadata", empty_meta)
        monkeypatch.setattr(
            "ansible_know.manifest_builder.CORE_PAGES",
            {"ansible": [f"playbook_guide/page{i}.html" for i in range(2)]},
        )

        with pytest.raises(AnsibleKnowError, match="2/2 core-page fetches failed"):
            await build_ansible_core_manifest()

    @pytest.mark.asyncio
    async def test_core_empty_inventory_raises(self, monkeypatch):
        async def empty_inv(url, client=None):
            return []

        monkeypatch.setattr("ansible_know.manifest_builder.fetch_objects_inv", empty_inv)

        with pytest.raises(AnsibleKnowError, match="no guide pages"):
            await build_ansible_core_manifest()

    @pytest.mark.asyncio
    async def test_empty_page_content_counts_as_failure(self, monkeypatch):
        # An empty-but-successful 200 response must count as a failed
        # fetch: a truthy dict of empty strings would silently ship a
        # hollow manifest past the degraded guards (#284 review).
        # Exercised through the real parser chain (fetch_rtd_markdown).
        urls = [
            "https://docs.ansible.com/projects/lint/a/",
            "https://docs.ansible.com/projects/lint/b/",
        ]

        async def fake_sitemap(*a, **kw):
            return urls

        async def empty_markdown(url, client):
            return ("", "Some Title", 0)

        monkeypatch.setattr("ansible_know.manifest_builder.fetch_sitemap_urls", fake_sitemap)
        monkeypatch.setattr(
            "ansible_know.manifest_builder.fetch_rtd_markdown", empty_markdown,
        )

        with pytest.raises(AnsibleKnowError, match="refusing to write a degraded"):
            await build_ecosystem_manifest("lint")

    @pytest.mark.asyncio
    async def test_whitespace_only_content_counts_as_failure(self, monkeypatch):
        urls = ["https://docs.ansible.com/projects/lint/a/"]

        async def fake_sitemap(*a, **kw):
            return urls

        async def whitespace_markdown(url, client):
            return ("   \n\n  ", "Title", 0)

        monkeypatch.setattr("ansible_know.manifest_builder.fetch_sitemap_urls", fake_sitemap)
        monkeypatch.setattr(
            "ansible_know.manifest_builder.fetch_rtd_markdown", whitespace_markdown,
        )

        with pytest.raises(AnsibleKnowError, match="refusing to write a degraded"):
            await build_ecosystem_manifest("lint")
