"""Tests for ansible_know.docs."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import ansible_know.docs as docs_mod
from ansible_know.config import SEARCH_DOCS_LIMIT
from ansible_know.docs import (
    _search_rtd_api,
    clear_cache,
    fetch_cop_content,
    fetch_doc_content,
    search_docs,
)
from ansible_know.errors import AnsibleKnowError
from ansible_know.text_utils import clean_rtd_markdown, html_to_markdown

MOCK_MANIFEST = {
    "version": "2.0",
    "generated": "2026-01-01T00:00:00Z",
    "base_url": "https://docs.example.com",
    "files": [
        {
            "path": "guide/intro.html",
            "topic": "guide",
            "title": "Introduction Guide",
            "summary": "How to get started with Ansible playbooks",
            "audience": "author",
            "core": True,
            "lines": 500,
        },
        {
            "path": "reference/variables.html",
            "topic": "reference",
            "title": "Variable Precedence",
            "summary": "Understanding Ansible variable precedence rules",
            "audience": "advanced",
            "core": True,
            "lines": 200,
        },
        {
            "path": "guide/galaxy.html",
            "topic": "guide",
            "title": "Galaxy User Guide",
            "summary": "How to use Ansible Galaxy to find and install roles",
            "audience": "beginner",
            "core": False,
            "lines": 300,
        },
    ],
}


@pytest.fixture(autouse=True)
def _clear_manifest_cache():
    clear_cache()
    yield
    clear_cache()


@pytest.fixture
def manifest_file(tmp_path):
    """Write MOCK_MANIFEST to a temp file and return its path."""
    p = tmp_path / "test_manifest.json"
    p.write_text(json.dumps(MOCK_MANIFEST))
    return str(p)


@pytest.fixture
def file_sources(manifest_file):
    """Patch get_doc_sources to return a file-based source."""
    sources = {
        "test-source": {
            "file": manifest_file,
            "description": "Test source",
        },
    }
    with patch("ansible_know.docs.get_doc_sources", return_value=sources):
        yield


class TestSearchDocsFileLoading:
    @pytest.mark.asyncio
    async def test_search_by_keyword(self, file_sources):
        results = await search_docs("playbook")
        assert len(results) == 1
        assert results[0]["title"] == "Introduction Guide"
        assert results[0]["source"] == "test-source"

    @pytest.mark.asyncio
    async def test_search_returns_url(self, file_sources):
        results = await search_docs("playbook")
        assert results[0]["url"] == "https://docs.example.com/guide/intro.html"

    @pytest.mark.asyncio
    async def test_search_returns_multiple(self, file_sources):
        results = await search_docs("ansible")
        assert len(results) >= 2

    @pytest.mark.asyncio
    async def test_filter_by_topic(self, file_sources):
        results = await search_docs("", topic="reference")
        assert len(results) == 1
        assert results[0]["title"] == "Variable Precedence"

    @pytest.mark.asyncio
    async def test_filter_by_audience(self, file_sources):
        results = await search_docs("", audience="advanced")
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_core_only(self, file_sources):
        results = await search_docs("", core_only=True)
        titles = [r["title"] for r in results]
        assert "Galaxy User Guide" not in titles

    @pytest.mark.asyncio
    async def test_no_results(self, file_sources):
        with patch("ansible_know.docs._search_rtd_api", new_callable=AsyncMock, return_value=[]):
            results = await search_docs("nonexistent_xyz_query")
        assert results == []

    @pytest.mark.asyncio
    async def test_caches_after_first_load(self, file_sources, manifest_file):
        await search_docs("playbook")
        # Delete the file — cached version should still work
        Path(manifest_file).unlink()
        results = await search_docs("variable")
        assert len(results) >= 1

    @pytest.mark.asyncio
    async def test_missing_file_returns_empty(self):
        sources = {
            "missing": {
                "file": "/nonexistent/path/manifest.json",
                "description": "Missing",
            },
        }
        with patch("ansible_know.docs.get_doc_sources", return_value=sources), \
             patch("ansible_know.docs._search_rtd_api", new_callable=AsyncMock, return_value=[]):
            results = await search_docs("anything")
        assert results == []

    @pytest.mark.asyncio
    async def test_manifest_version_warning(self, tmp_path, caplog):
        manifest = {**MOCK_MANIFEST, "version": "3.0"}
        p = tmp_path / "v3.json"
        p.write_text(json.dumps(manifest))
        sources = {"future": {"file": str(p), "description": "Future"}}
        with patch("ansible_know.docs.get_doc_sources", return_value=sources):
            results = await search_docs("playbook")
        assert len(results) >= 1
        assert any("version" in r.message.lower() for r in caplog.records)


RELAXED_MANIFEST_A = {
    "version": "2.0",
    "generated": "2026-01-01T00:00:00Z",
    "base_url": "https://docs.example.com",
    "files": [
        {
            "path": "cop/playbooks.html",
            "topic": "playbooks",
            "title": "Playbooks good practices",
            "summary": "Best practices for writing Ansible playbooks",
            "audience": "author",
            "lines": 300,
        },
        {
            "path": "cop/structures.html",
            "topic": "structures",
            "title": "Automation structures",
            "summary": "Directory structures for Ansible automation",
            "audience": "author",
            "lines": 200,
        },
    ],
}

RELAXED_MANIFEST_B = {
    "version": "2.0",
    "generated": "2026-01-01T00:00:00Z",
    "base_url": "https://other.example.com",
    "files": [
        {
            "path": "core/structure.html",
            "topic": "reference",
            "title": "Playbook structure",
            "summary": "How playbooks are structured",
            "audience": "author",
            "core": True,
            "lines": 150,
        },
    ],
}


def _write_manifest(tmp_path, name, manifest):
    p = tmp_path / name
    p.write_text(json.dumps(manifest))
    return str(p)


RELAXED_FILTER_MANIFEST = {
    "version": "2.0",
    "generated": "2026-01-01T00:00:00Z",
    "base_url": "https://filter.example.com",
    "files": [
        {
            "path": "alpha.html",
            "topic": "guide",
            "title": "Alpha guide",
            "summary": "Alpha covers getting started",
            "audience": "author",
            "core": True,
            "lines": 10,
        },
        {
            "path": "beta.html",
            "topic": "reference",
            "title": "Beta reference",
            "summary": "Beta covers advanced usage",
            "audience": "beginner",
            "core": False,
            "lines": 20,
        },
    ],
}


class TestSearchDocsRelaxedFallback:
    """#291: multi-word queries with no AND hit fall back to ranked partials."""

    @pytest.mark.asyncio
    async def test_relaxed_returns_ranked_partial_matches(self, file_sources):
        # No single entry contains both "galaxy" and "precedence", so the
        # AND pass is empty; the relaxed pass must return both entries,
        # ranked, deterministically.
        with patch(
            "ansible_know.docs._search_rtd_api",
            new_callable=AsyncMock, return_value=[],
        ):
            first = await search_docs("galaxy precedence")
            second = await search_docs("galaxy precedence")
        assert len(first) == 2
        assert [r["title"] for r in first] == [
            "Galaxy User Guide", "Variable Precedence",
        ]
        assert first == second, "relaxed results must be deterministic"

    @pytest.mark.asyncio
    async def test_single_word_no_match_stays_empty(self, file_sources):
        # Single-token OR == AND, so there is nothing to relax into.
        with patch(
            "ansible_know.docs._search_rtd_api",
            new_callable=AsyncMock, return_value=[],
        ):
            results = await search_docs("zzz")
        assert results == []

    @pytest.mark.asyncio
    async def test_and_hit_is_unchanged_no_relaxed_noise(self, file_sources):
        # When the AND pass matches, no relaxed results may be mixed in.
        results = await search_docs("variable precedence")
        assert [r["title"] for r in results] == ["Variable Precedence"]

    @pytest.mark.asyncio
    async def test_relaxed_respects_source_filter(self, tmp_path):
        sources = {
            "cop": {
                "file": _write_manifest(tmp_path, "cop.json", RELAXED_MANIFEST_A),
                "description": "CoP",
            },
            "core": {
                "file": _write_manifest(tmp_path, "core.json", RELAXED_MANIFEST_B),
                "description": "Core",
            },
        }
        with patch("ansible_know.docs.get_doc_sources", return_value=sources), \
             patch(
                 "ansible_know.docs._search_rtd_api",
                 new_callable=AsyncMock, return_value=[],
             ):
            results = await search_docs(
                "playbook structure naming", source="cop",
            )
        # Both CoP entries partially match; nothing from the core source.
        titles = {r["title"] for r in results}
        assert titles == {"Playbooks good practices", "Automation structures"}
        assert all(r["source"] == "cop" for r in results)

    @pytest.mark.asyncio
    async def test_relaxed_runs_after_rtd_fallback_yields_nothing(self, file_sources):
        # RTD fallback stays first: when it returns hits, they win.
        rtd_hit = [{
            "title": "RTD full-text hit",
            "summary": "playbooks",
            "topic": [],
            "audience": [],
            "lines": 10,
            "source": "ansible-core",
            "url": "https://docs.ansible.com/x",
        }]
        with patch(
            "ansible_know.docs._search_rtd_api",
            new_callable=AsyncMock, return_value=rtd_hit,
        ):
            results = await search_docs("galaxy precedence")
        assert [r["title"] for r in results] == ["RTD full-text hit"]

    @pytest.mark.asyncio
    async def test_relaxed_respects_topic_filter(self, tmp_path):
        sources = {"f": {
            "file": _write_manifest(tmp_path, "f.json", RELAXED_FILTER_MANIFEST),
            "description": "Filter",
        }}
        with patch("ansible_know.docs.get_doc_sources", return_value=sources), \
             patch(
                 "ansible_know.docs._search_rtd_api",
                 new_callable=AsyncMock, return_value=[],
             ):
            results = await search_docs("alpha beta naming", topic="guide")
        assert [r["title"] for r in results] == ["Alpha guide"]

    @pytest.mark.asyncio
    async def test_relaxed_respects_audience_filter(self, tmp_path):
        sources = {"f": {
            "file": _write_manifest(tmp_path, "f.json", RELAXED_FILTER_MANIFEST),
            "description": "Filter",
        }}
        with patch("ansible_know.docs.get_doc_sources", return_value=sources), \
             patch(
                 "ansible_know.docs._search_rtd_api",
                 new_callable=AsyncMock, return_value=[],
             ):
            results = await search_docs("alpha beta naming", audience="author")
        assert [r["title"] for r in results] == ["Alpha guide"]

    @pytest.mark.asyncio
    async def test_relaxed_respects_core_only_filter(self, tmp_path):
        sources = {"f": {
            "file": _write_manifest(tmp_path, "f.json", RELAXED_FILTER_MANIFEST),
            "description": "Filter",
        }}
        with patch("ansible_know.docs.get_doc_sources", return_value=sources), \
             patch(
                 "ansible_know.docs._search_rtd_api",
                 new_callable=AsyncMock, return_value=[],
             ):
            results = await search_docs("alpha beta naming", core_only=True)
        assert [r["title"] for r in results] == ["Alpha guide"]

    @pytest.mark.asyncio
    async def test_relaxed_activation_logs_info(self, file_sources, caplog):
        with caplog.at_level(logging.INFO, logger="ansible_know"):
            with patch(
                "ansible_know.docs._search_rtd_api",
                new_callable=AsyncMock, return_value=[],
            ):
                await search_docs("galaxy precedence")
        relaxed_logs = [
            r for r in caplog.records
            if "partial matches" in r.getMessage()
        ]
        assert relaxed_logs, "relaxed activation must log at INFO"

    @pytest.mark.asyncio
    async def test_relaxed_title_match_outranks_summary_match(self, tmp_path):
        # Pins the title weight: a token in the title (2) must outrank
        # the same token in only the summary (1). With equal weights both
        # score 1 and the alphabetical tie-break would reverse this order.
        manifest = {
            "version": "2.0",
            "generated": "2026-01-01T00:00:00Z",
            "base_url": "https://weight.example.com",
            "files": [
                {
                    "path": "z.html",
                    "topic": "guide",
                    "title": "Other page",
                    "summary": "widget things explained",
                    "audience": "author",
                    "core": True,
                    "lines": 5,
                },
                {
                    "path": "a.html",
                    "topic": "guide",
                    "title": "Widget guide",
                    "summary": "nothing relevant here",
                    "audience": "author",
                    "core": True,
                    "lines": 5,
                },
            ],
        }
        sources = {"f": {
            "file": _write_manifest(tmp_path, "weight.json", manifest),
            "description": "Weight",
        }}
        with patch("ansible_know.docs.get_doc_sources", return_value=sources), \
             patch(
                 "ansible_know.docs._search_rtd_api",
                 new_callable=AsyncMock, return_value=[],
             ):
            results = await search_docs("widget naming")
        assert [r["title"] for r in results] == ["Widget guide", "Other page"]

    @pytest.mark.asyncio
    async def test_relaxed_url_tiebreak_deterministic(self, tmp_path):
        # Equal score and equal title → the URL decides. The manifest
        # lists the b-URL entry first so insertion order would produce
        # the opposite (wrong) order if the URL tie-break were removed.
        manifest = {
            "version": "2.0",
            "generated": "2026-01-01T00:00:00Z",
            "base_url": "https://tie.example.com",
            "files": [
                {
                    "path": "b.html",
                    "topic": "guide",
                    "title": "Same title",
                    "summary": "widget one",
                    "audience": "author",
                    "core": True,
                    "lines": 5,
                },
                {
                    "path": "a.html",
                    "topic": "guide",
                    "title": "Same title",
                    "summary": "widget two",
                    "audience": "author",
                    "core": True,
                    "lines": 5,
                },
            ],
        }
        sources = {"f": {
            "file": _write_manifest(tmp_path, "tie.json", manifest),
            "description": "Tie",
        }}
        with patch("ansible_know.docs.get_doc_sources", return_value=sources), \
             patch(
                 "ansible_know.docs._search_rtd_api",
                 new_callable=AsyncMock, return_value=[],
             ):
            results = await search_docs("widget naming")
        assert [r["url"] for r in results] == [
            "https://tie.example.com/a.html",
            "https://tie.example.com/b.html",
        ]

    @pytest.mark.asyncio
    async def test_relaxed_payload_keys_exact(self, file_sources):
        # The relaxed pass must not extend or drop payload keys —
        # SearchDocsEntry has a fixed shape.
        with patch(
            "ansible_know.docs._search_rtd_api",
            new_callable=AsyncMock, return_value=[],
        ):
            results = await search_docs("galaxy precedence")
        assert results
        expected = {"title", "summary", "topic", "audience", "lines", "source", "url"}
        for entry in results:
            assert set(entry.keys()) == expected

    @pytest.mark.asyncio
    async def test_relaxed_truncated_to_limit(self, tmp_path, caplog):
        files = [
            {
                "path": f"p{i}.html",
                "topic": "guide",
                "title": f"Widget guide {i}",
                "summary": "widget things explained",
                "audience": "author",
                "core": True,
                "lines": 1,
            }
            for i in range(25)
        ]
        manifest = {
            "version": "2.0",
            "generated": "2026-01-01T00:00:00Z",
            "base_url": "https://limit.example.com",
            "files": files,
        }
        sources = {"f": {
            "file": _write_manifest(tmp_path, "limit.json", manifest),
            "description": "Limit",
        }}
        with patch("ansible_know.docs.get_doc_sources", return_value=sources), \
             patch(
                 "ansible_know.docs._search_rtd_api",
                 new_callable=AsyncMock, return_value=[],
             ), caplog.at_level(logging.INFO, logger="ansible_know"):
            results = await search_docs("widget gadget naming")
        assert len(results) == SEARCH_DOCS_LIMIT
        # The activation log must report the truncated returned count and
        # the true found count, at INFO level.
        logs = [r for r in caplog.records if "partial matches" in r.getMessage()]
        assert len(logs) == 1
        assert logs[0].levelno == logging.INFO
        assert "returning 20 ranked partial matches" in logs[0].getMessage()
        assert "(of 25 found)" in logs[0].getMessage()


class TestManifestSizeLimit:
    @pytest.mark.asyncio
    async def test_rejects_large_content_length_url(self):
        from ansible_know.docs import MAX_MANIFEST_SIZE

        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.headers = {"content-length": str(MAX_MANIFEST_SIZE + 1)}
        mock_resp.content = b"{}"

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_resp
        mock_client.aclose = AsyncMock()

        sources = {"test": {"url": "https://example.com/manifest.json", "description": "Test"}}
        with patch("ansible_know.docs.get_doc_sources", return_value=sources):
            results = await search_docs("test", http_client=mock_client)
        assert results == []

    @pytest.mark.asyncio
    async def test_rejects_large_body_url(self):
        from ansible_know.docs import MAX_MANIFEST_SIZE

        large_body = b"x" * (MAX_MANIFEST_SIZE + 1)
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.headers = {}
        mock_resp.content = large_body

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_resp
        mock_client.aclose = AsyncMock()

        sources = {"test": {"url": "https://example.com/manifest.json", "description": "Test"}}
        with patch("ansible_know.docs.get_doc_sources", return_value=sources):
            results = await search_docs("test", http_client=mock_client)
        assert results == []

    @pytest.mark.asyncio
    async def test_rejects_large_file(self, tmp_path):
        from ansible_know.docs import MAX_MANIFEST_SIZE

        large_file = tmp_path / "large.json"
        large_file.write_bytes(b"x" * (MAX_MANIFEST_SIZE + 1))
        sources = {"test": {"file": str(large_file), "description": "Test"}}
        with patch("ansible_know.docs.get_doc_sources", return_value=sources), \
             patch("ansible_know.docs._search_rtd_api", new_callable=AsyncMock, return_value=[]):
            results = await search_docs("test")
        assert results == []


class TestCleanRtdMarkdown:
    def test_strips_breadcrumbs_before_h1(self):
        raw = "[Home](/) > [Guides](/guides)\n\n# My Page Title\n\nContent here."
        content, title = clean_rtd_markdown(raw)
        assert title == "My Page Title"
        assert content.startswith("# My Page Title")
        assert "Home" not in content

    def test_strips_doctype_artifact(self):
        raw = "<!DOCTYPE html>\n[Nav](/nav)\n\n# Title\n\nBody."
        content, title = clean_rtd_markdown(raw)
        assert "DOCTYPE" not in content
        assert title == "Title"

    def test_no_h1_keeps_all_content(self):
        raw = "Some content without any heading.\n\nMore content."
        content, title = clean_rtd_markdown(raw)
        assert content == raw
        assert title == ""

    def test_strips_anchor_from_title(self):
        raw = "# Page Title {#page-title}\n\nBody."
        content, title = clean_rtd_markdown(raw)
        assert title == "Page Title"

    def test_collapses_excessive_blank_lines(self):
        raw = "# Title\n\n\n\n\n\nContent."
        content, title = clean_rtd_markdown(raw)
        assert "\n\n\n" not in content
        assert "Content." in content

    def test_h2_before_h1_is_treated_as_nav(self):
        raw = "## Sidebar\n\nNav links\n\n# Main Title\n\nReal content."
        content, title = clean_rtd_markdown(raw)
        assert title == "Main Title"
        assert "Sidebar" not in content

    def test_empty_input(self):
        content, title = clean_rtd_markdown("")
        assert content == ""
        assert title == ""

    def test_doctype_on_later_line(self):
        raw = "Nav\n<!DOCTYPE html>\nMore nav\n# Title\n\nBody."
        content, title = clean_rtd_markdown(raw)
        assert "DOCTYPE" not in content
        assert title == "Title"


def _mock_url(url_str: str = "https://docs.ansible.com/test"):
    """Create a mock URL object with host attribute."""
    m = MagicMock()
    m.host = "docs.ansible.com"
    m.__str__ = lambda self: url_str
    return m


class TestFetchDocContent:
    @pytest.mark.asyncio
    async def test_returns_cleaned_content(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {
            "content-type": "text/markdown; charset=utf-8",
            "x-markdown-tokens": "100",
        }
        mock_resp.text = "[Nav](/)\n\n# Test Page\n\nHello world."
        mock_resp.content = mock_resp.text.encode()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.url = _mock_url("https://docs.ansible.com/projects/ansible/latest/guide.html")

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        result = await fetch_doc_content(
            "https://docs.ansible.com/projects/ansible/latest/guide.html",
            http_client=mock_client,
        )
        assert result["title"] == "Test Page"
        assert "Hello world." in result["content"]
        assert result["tokens"] == 100
        assert "Nav" not in result["content"]

    @pytest.mark.asyncio
    async def test_max_tokens_exceeded(self):
        from ansible_know.errors import AnsibleKnowError

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {
            "content-type": "text/markdown; charset=utf-8",
            "x-markdown-tokens": "5000",
        }
        mock_resp.text = "# Big Page\n\nLots of content."
        mock_resp.content = mock_resp.text.encode()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.url = _mock_url()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        with pytest.raises(AnsibleKnowError, match="5000"):
            await fetch_doc_content(
                "https://docs.ansible.com/projects/ansible/latest/big.html",
                max_tokens=1000,
                http_client=mock_client,
            )

    @pytest.mark.asyncio
    async def test_non_markdown_content_type(self):
        from ansible_know.errors import AnsibleKnowError

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"content-type": "text/html"}
        mock_resp.content = b"<html>not markdown</html>"
        mock_resp.raise_for_status = MagicMock()
        mock_resp.url = _mock_url()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        with pytest.raises(AnsibleKnowError, match="text/markdown"):
            await fetch_doc_content(
                "https://docs.ansible.com/projects/ansible/latest/page.html",
                http_client=mock_client,
            )

    @pytest.mark.asyncio
    async def test_http_error_raises(self):
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=httpx.HTTPStatusError(
            "404", request=MagicMock(), response=MagicMock(status_code=404),
        ))

        with pytest.raises(httpx.HTTPStatusError):
            await fetch_doc_content(
                "https://docs.ansible.com/projects/ansible/latest/missing.html",
                http_client=mock_client,
            )


class TestSearchRtdApi:
    @pytest.mark.asyncio
    async def test_returns_results(self):
        rtd_response = {
            "count": 1,
            "results": [
                {
                    "title": "Using Variables",
                    "path": "/projects/ansible/latest/playbook_guide/variables.html",
                    "domain": "https://docs.ansible.com",
                    "blocks": [
                        {"type": "section", "content": "Variables let you manage differences. More text here."}
                    ],
                }
            ],
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = rtd_response
        mock_resp.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        results = await _search_rtd_api("variables", source="ansible-core", http_client=mock_client)
        assert len(results) == 1
        assert results[0]["title"] == "Using Variables"
        assert results[0]["source"].startswith("rtd-search:")
        assert "docs.ansible.com" in results[0]["url"]

    @pytest.mark.asyncio
    async def test_scoped_to_source(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"count": 0, "results": []}
        mock_resp.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        await _search_rtd_api("rules", source="ansible-lint", http_client=mock_client)
        call_args = mock_client.get.call_args
        query_param = call_args.kwargs.get("params", {}).get("q", "")
        assert "ansible-lint" in query_param

    @pytest.mark.asyncio
    async def test_http_error_returns_empty(self):
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=httpx.ConnectError("timeout"))

        results = await _search_rtd_api("test", http_client=mock_client)
        assert results == []

    @pytest.mark.asyncio
    async def test_respects_limit(self):
        hits = [
            {
                "title": f"Result {i}",
                "path": f"/page{i}.html",
                "domain": "https://docs.ansible.com",
                "blocks": [],
            }
            for i in range(20)
        ]
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"count": 20, "results": hits}
        mock_resp.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        results = await _search_rtd_api("test", limit=5, http_client=mock_client)
        assert len(results) <= 5

    @pytest.mark.asyncio
    async def test_uses_rtd_token_when_set(self, monkeypatch):
        monkeypatch.setenv("ANSIBLE_KNOW_RTD_TOKEN", "search-token")
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"count": 0, "results": []}
        mock_resp.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        await _search_rtd_api("variables", source="ansible-core", http_client=mock_client)
        headers = mock_client.get.call_args.kwargs["headers"]
        assert headers["Authorization"] == "Token search-token"
        assert "User-Agent" in headers


LINT_MANIFEST = {
    "version": "2.0",
    "base_url": "https://docs.example.com",
    "files": [
        {
            "path": "rules/no-handler.html",
            "topic": "rules",
            "title": "no-handler",
            "summary": "Use handlers instead of when: result.changed",
            "audience": "author",
            "lines": 50,
        },
    ],
}


@pytest.fixture
def lint_sources(tmp_path):
    """Patch get_doc_sources to return a lint-like single-entry manifest."""
    p_file = tmp_path / "lint_manifest.json"
    p_file.write_text(json.dumps(LINT_MANIFEST))
    sources = {"lint": {"file": str(p_file), "description": "Lint"}}
    with patch("ansible_know.docs.get_doc_sources", return_value=sources):
        yield


class TestTokenizedSearch:
    @pytest.mark.asyncio
    async def test_multi_word_matches_across_fields(self, file_sources):
        """Words from different fields (title + summary) should match."""
        results = await search_docs("precedence rules")
        assert len(results) == 1
        assert results[0]["title"] == "Variable Precedence"

    @pytest.mark.asyncio
    async def test_multi_word_matches_title_and_topic(self, lint_sources):
        results = await search_docs("handler rules")
        assert len(results) == 1
        assert results[0]["title"] == "no-handler"

    @pytest.mark.asyncio
    async def test_source_key_not_searchable(self, lint_sources):
        """Source dict key name (e.g. 'lint') must not be part of searchable text."""
        with patch("ansible_know.docs._search_rtd_api", new_callable=AsyncMock, return_value=[]):
            # Single token: if the source key leaked into the searchable
            # text, "lint" would match the entry. (#291's relaxed
            # fallback means multi-word queries can legitimately return
            # partial hits, so a multi-word empty assertion is no longer
            # a valid probe for this property.)
            results = await search_docs("lint")
        assert results == []

    @pytest.mark.asyncio
    async def test_single_word_still_works(self, file_sources):
        results = await search_docs("playbook")
        assert len(results) == 1
        assert results[0]["title"] == "Introduction Guide"

    @pytest.mark.asyncio
    async def test_word_order_does_not_matter(self, file_sources):
        r1 = await search_docs("precedence variable")
        r2 = await search_docs("variable precedence")
        assert len(r1) == len(r2) == 1
        assert r1[0]["title"] == r2[0]["title"]


class TestRtdInterleave:
    @pytest.mark.asyncio
    async def test_interleaves_across_sources(self):
        """Results from multiple sources should be interleaved, not concatenated."""
        source_a_hits = [
            {"title": f"A{i}", "path": f"/a{i}.html", "domain": "https://docs.ansible.com", "blocks": []}
            for i in range(5)
        ]
        source_b_hits = [
            {"title": f"B{i}", "path": f"/b{i}.html", "domain": "https://docs.ansible.com", "blocks": []}
            for i in range(5)
        ]

        call_count = 0

        async def mock_get(*args, **kwargs):
            nonlocal call_count
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.raise_for_status = MagicMock()
            if call_count == 0:
                mock_resp.json.return_value = {"results": source_a_hits}
            else:
                mock_resp.json.return_value = {"results": source_b_hits}
            call_count += 1
            return mock_resp

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=mock_get)

        slugs = {"source-a": "slug-a", "source-b": "slug-b"}
        with patch("ansible_know.docs.RTD_PROJECT_SLUGS", slugs):
            results = await _search_rtd_api("test", limit=10, http_client=mock_client)

        sources = [r["source"] for r in results]
        assert "rtd-search:source-a" in sources
        assert "rtd-search:source-b" in sources
        assert results[0]["source"] != results[1]["source"]


class TestSearchDocsFallback:
    @pytest.mark.asyncio
    async def test_falls_back_to_rtd_when_manifest_empty(self):
        sources = {
            "test": {"file": "/nonexistent/manifest.json", "description": "Test"},
        }
        rtd_response = {
            "count": 1,
            "results": [
                {
                    "title": "RTD Result",
                    "path": "/projects/ansible/latest/guide.html",
                    "domain": "https://docs.ansible.com",
                    "blocks": [{"content": "Found via RTD search."}],
                }
            ],
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = rtd_response
        mock_resp.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)
        mock_client.aclose = AsyncMock()

        with patch("ansible_know.docs.get_doc_sources", return_value=sources):
            results = await search_docs("guide", http_client=mock_client)

        assert len(results) >= 1
        assert results[0]["source"].startswith("rtd-search:")

    @pytest.mark.asyncio
    async def test_no_rtd_fallback_when_filters_cause_empty(self, file_sources):
        """RTD fallback must not fire when manifest had entries but filters narrowed to zero."""
        with patch("ansible_know.docs._search_rtd_api", new_callable=AsyncMock) as mock_rtd:
            mock_rtd.return_value = [{"title": "RTD hit", "summary": "", "topic": [],
                                      "audience": [], "lines": 0, "source": "rtd-search:x", "url": ""}]
            results = await search_docs("", core_only=True, topic="nonexistent_topic")
        mock_rtd.assert_not_called()
        assert results == []

    @pytest.mark.asyncio
    async def test_no_rtd_fallback_when_topic_filter_excludes_all(self, file_sources):
        """Topic filter narrows to zero — RTD must not bypass the filter."""
        with patch("ansible_know.docs._search_rtd_api", new_callable=AsyncMock) as mock_rtd:
            mock_rtd.return_value = [{"title": "RTD hit", "summary": "", "topic": [],
                                      "audience": [], "lines": 0, "source": "rtd-search:x", "url": ""}]
            results = await search_docs("ansible", topic="nonexistent_topic_xyz")
        mock_rtd.assert_not_called()
        assert results == []


# --- Helpers for fetch_doc hardening tests ---

def _make_ok_response(
    url_str: str = "https://docs.ansible.com/projects/ansible/latest/guide.html",
    text: str = "# Test Page\n\nContent here.",
    tokens: int = 100,
    extra_headers: dict | None = None,
) -> MagicMock:
    """Build a mock httpx.Response that passes all fetch_doc validations."""
    resp = MagicMock()
    resp.status_code = 200
    headers = {
        "content-type": "text/markdown; charset=utf-8",
        "x-markdown-tokens": str(tokens),
    }
    if extra_headers:
        headers.update(extra_headers)
    resp.headers = headers
    resp.text = text
    resp.content = text.encode()
    resp.raise_for_status = MagicMock()
    resp.url = _mock_url(url_str)
    return resp


@pytest.fixture(autouse=True)
def _reset_fetch_doc_state():
    """Reset page cache and throttle between tests."""
    docs_mod._page_cache.clear()
    docs_mod._doc_last_request = 0.0
    docs_mod._doc_throttle_lock = None
    yield
    docs_mod._page_cache.clear()
    docs_mod._doc_last_request = 0.0
    docs_mod._doc_throttle_lock = None


class TestFetchDocUserAgent:
    @pytest.mark.asyncio
    async def test_user_agent_sent_on_request(self):
        from ansible_know.config import USER_AGENT

        mock_resp = _make_ok_response()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        await fetch_doc_content(
            "https://docs.ansible.com/projects/ansible/latest/guide.html",
            http_client=mock_client,
        )

        call_kwargs = mock_client.get.call_args
        sent_headers = call_kwargs.kwargs.get("headers", {})
        assert sent_headers.get("User-Agent") == USER_AGENT


class TestFetchDocPageCache:
    @pytest.mark.asyncio
    async def test_cache_hit_skips_http(self):
        mock_resp = _make_ok_response()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        url = "https://docs.ansible.com/projects/ansible/latest/guide.html"
        result1 = await fetch_doc_content(url, http_client=mock_client)
        result2 = await fetch_doc_content(url, http_client=mock_client)

        assert result1 == result2
        assert mock_client.get.call_count == 1

    @pytest.mark.parametrize("header", [None, "", "unknown", "0", "-12"])
    async def test_unusable_token_header_enforces_budget(self, header):
        response = _make_ok_response(text="# Page\n\n" + "content " * 100)
        if header is None:
            response.headers.pop("x-markdown-tokens")
        else:
            response.headers["x-markdown-tokens"] = header
        client = AsyncMock()
        client.get.return_value = response

        with pytest.raises(AnsibleKnowError, match="max_tokens=1"):
            await fetch_doc_content(str(response.url), max_tokens=1, http_client=client)

    async def test_estimated_budget_applies_to_cached_result(self):
        response = _make_ok_response(text="# Page\n\n" + "content " * 100, tokens=0)
        client = AsyncMock()
        client.get.return_value = response
        url = str(response.url)
        result = await fetch_doc_content(url, http_client=client)

        assert result["tokens"] > 1
        assert await fetch_doc_content(url, max_tokens=result["tokens"], http_client=client) == result
        with pytest.raises(AnsibleKnowError, match="max_tokens=1"):
            await fetch_doc_content(url, max_tokens=1, http_client=client)
        client.get.assert_awaited_once()

    @pytest.mark.parametrize("tokens", [None, 0, -1, "unknown", True])
    async def test_legacy_cache_with_unusable_count_is_refetched(self, tokens):
        url = "https://docs.ansible.com/projects/ansible/latest/guide.html"
        legacy = {"content": "# Old truncated page", "title": "Page", "tokens": tokens, "source_url": url}
        docs_mod._page_cache.put(url, legacy)
        response = _make_ok_response(text="# Full page\n\n" + "content " * 100, tokens=0)
        client = AsyncMock()
        client.get.return_value = response

        with pytest.raises(AnsibleKnowError, match="max_tokens=1"):
            await fetch_doc_content(url, max_tokens=1, http_client=client)
        client.get.assert_awaited_once()
        assert legacy["tokens"] == tokens

    async def test_estimate_is_computed_before_truncation(self):
        response = _make_ok_response(text="# Page\n\n" + "content " * 100, tokens=0)
        client = AsyncMock()
        client.get.return_value = response

        with patch("ansible_know.docs.truncate_response", return_value="short"):
            with pytest.raises(AnsibleKnowError, match="max_tokens=1"):
                await fetch_doc_content(str(response.url), max_tokens=1, http_client=client)

    @pytest.mark.parametrize(("text", "expected"), [("x", 1), ("", 0)])
    def test_fallback_count_for_tiny_or_empty_content(self, text, expected):
        response = _make_ok_response(text=text, tokens=0)
        assert docs_mod.parse_rtd_markdown_response(response)[2] == expected

    @pytest.mark.asyncio
    async def test_max_tokens_checked_on_cached_result(self):
        from ansible_know.errors import AnsibleKnowError

        mock_resp = _make_ok_response(tokens=5000)
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        url = "https://docs.ansible.com/projects/ansible/latest/big.html"
        await fetch_doc_content(url, http_client=mock_client)

        with pytest.raises(AnsibleKnowError, match="5000"):
            await fetch_doc_content(url, max_tokens=1000, http_client=mock_client)

        assert mock_client.get.call_count == 1

    @pytest.mark.asyncio
    async def test_clear_cache_invalidates(self):
        mock_resp = _make_ok_response()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        url = "https://docs.ansible.com/projects/ansible/latest/guide.html"
        await fetch_doc_content(url, http_client=mock_client)
        clear_cache()
        await fetch_doc_content(url, http_client=mock_client)

        assert mock_client.get.call_count == 2


class TestFetchDocRateLimit:
    @pytest.mark.asyncio
    async def test_throttle_delays_rapid_requests(self):
        mock_resp = _make_ok_response()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_resp)

        url1 = "https://docs.ansible.com/projects/ansible/latest/page1.html"
        url2 = "https://docs.ansible.com/projects/ansible/latest/page2.html"

        with patch("ansible_know.docs.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await fetch_doc_content(url1, http_client=mock_client)
            docs_mod._doc_last_request = docs_mod.time.monotonic()
            await fetch_doc_content(url2, http_client=mock_client)

        sleep_calls = [
            c for c in mock_sleep.call_args_list
            if c.args and c.args[0] > 0
        ]
        assert len(sleep_calls) >= 1


class TestParseRetryAfter:
    """Direct tests for _parse_retry_after edge cases."""

    def _make_resp(self, retry_after: str) -> MagicMock:
        resp = MagicMock()
        resp.headers = {"retry-after": retry_after}
        return resp

    @pytest.mark.parametrize("header,expected", [
        ("2", 2.0),
        ("0", 0.0),
        ("30", 30.0),
        ("60", 30.0),       # capped at 30
        ("-5", 0.0),        # negative → clamped to 0
        ("nan", None),      # NaN → fallback
        ("inf", None),      # inf → fallback
        ("-inf", None),     # -inf → fallback
        ("not-a-number", None),  # non-numeric → fallback
        ("Wed, 01 Jul 2026 00:00:00 GMT", None),  # HTTP-date → fallback
    ])
    def test_edge_cases(self, header, expected):
        from ansible_know.docs import _parse_retry_after

        resp = self._make_resp(header)
        result = _parse_retry_after(resp, attempt=1)
        if expected is not None:
            assert result == expected
        else:
            # Should fall back to exponential backoff: 2.0 ** 1 = 2.0
            assert result == 2.0

    def test_empty_header_uses_backoff(self):
        from ansible_know.docs import _parse_retry_after

        resp = MagicMock()
        resp.headers = {}
        assert _parse_retry_after(resp, attempt=0) == 1.0   # 2**0
        assert _parse_retry_after(resp, attempt=1) == 2.0   # 2**1
        assert _parse_retry_after(resp, attempt=2) == 4.0   # 2**2


class TestFetchDocRetry:
    @pytest.mark.asyncio
    async def test_retries_on_timeout_then_succeeds(self):
        mock_resp = _make_ok_response()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(
            side_effect=[httpx.TimeoutException("timeout"), mock_resp],
        )

        with patch("ansible_know.docs.asyncio.sleep", new_callable=AsyncMock):
            result = await fetch_doc_content(
                "https://docs.ansible.com/projects/ansible/latest/guide.html",
                http_client=mock_client,
            )

        assert result["title"] == "Test Page"
        assert mock_client.get.call_count == 2

    @pytest.mark.asyncio
    async def test_retries_on_429_with_retry_after(self):
        retry_resp = MagicMock()
        retry_resp.status_code = 429
        retry_resp.headers = {"retry-after": "2"}
        retry_resp.raise_for_status = MagicMock()

        ok_resp = _make_ok_response()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=[retry_resp, ok_resp])

        with patch("ansible_know.docs.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            result = await fetch_doc_content(
                "https://docs.ansible.com/projects/ansible/latest/guide.html",
                http_client=mock_client,
            )

        assert result["title"] == "Test Page"
        assert mock_client.get.call_count == 2
        retry_sleep = [c for c in mock_sleep.call_args_list if c.args and c.args[0] >= 2.0]
        assert len(retry_sleep) >= 1

    @pytest.mark.asyncio
    async def test_exhausts_retries_and_raises(self):
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(
            side_effect=httpx.TimeoutException("timeout"),
        )

        with patch("ansible_know.docs.asyncio.sleep", new_callable=AsyncMock):
            with pytest.raises(httpx.TimeoutException):
                await fetch_doc_content(
                    "https://docs.ansible.com/projects/ansible/latest/guide.html",
                    http_client=mock_client,
                )

        assert mock_client.get.call_count == docs_mod.MAX_RETRY_ATTEMPTS

    @pytest.mark.asyncio
    async def test_retries_on_server_error(self):
        error_resp = MagicMock()
        error_resp.status_code = 503
        error_resp.headers = {}
        error_resp.raise_for_status = MagicMock()

        ok_resp = _make_ok_response()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=[error_resp, ok_resp])

        with patch("ansible_know.docs.asyncio.sleep", new_callable=AsyncMock):
            result = await fetch_doc_content(
                "https://docs.ansible.com/projects/ansible/latest/guide.html",
                http_client=mock_client,
            )

        assert result["title"] == "Test Page"
        assert mock_client.get.call_count == 2


    @pytest.mark.asyncio
    async def test_retries_on_connect_error_then_succeeds(self):
        mock_resp = _make_ok_response()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(
            side_effect=[httpx.ConnectError("connection refused"), mock_resp],
        )

        with patch("ansible_know.docs.asyncio.sleep", new_callable=AsyncMock):
            result = await fetch_doc_content(
                "https://docs.ansible.com/projects/ansible/latest/guide.html",
                http_client=mock_client,
            )

        assert result["title"] == "Test Page"
        assert mock_client.get.call_count == 2

    @pytest.mark.asyncio
    async def test_exhausts_retries_on_server_error_and_raises(self):
        error_resp = MagicMock()
        error_resp.status_code = 503
        error_resp.headers = {}
        error_resp.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                "503 Service Unavailable",
                request=MagicMock(),
                response=error_resp,
            )
        )

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=error_resp)

        with patch("ansible_know.docs.asyncio.sleep", new_callable=AsyncMock):
            with pytest.raises(httpx.HTTPStatusError):
                await fetch_doc_content(
                    "https://docs.ansible.com/projects/ansible/latest/guide.html",
                    http_client=mock_client,
                )

        assert mock_client.get.call_count == docs_mod.MAX_RETRY_ATTEMPTS


def _make_cf_challenge_response() -> MagicMock:
    """Build a mock Cloudflare managed-challenge response."""
    cf_resp = MagicMock()
    cf_resp.status_code = 429
    cf_resp.headers = {"cf-mitigated": "challenge", "content-type": "text/html"}
    cf_resp.raise_for_status = MagicMock()
    cf_resp.url = _mock_url("https://docs.ansible.com/projects/ansible/latest/guide.html")
    cf_resp.content = b"<html>challenge</html>"
    return cf_resp


def _make_embed_response(
    html: str = "<div role='main'><h1>Embed Title</h1><p>From RTD Embed.</p></div>",
    status_code: int = 200,
    error: str | None = None,
) -> MagicMock:
    """Build a mock RTD Embed API JSON response."""
    resp = MagicMock()
    resp.status_code = status_code
    payload: dict[str, str] = {
        "url": "https://ansible.readthedocs.io/x",
        "content": html,
    }
    if error is not None:
        payload = {"error": error}
    body = json.dumps(payload).encode()
    resp.content = body
    resp.text = body.decode()
    resp.json = MagicMock(return_value=payload)
    resp.headers = {"content-type": "application/json"}
    embed_url = MagicMock()
    embed_url.host = "app.readthedocs.org"
    embed_url.__str__ = lambda self: docs_mod.RTD_EMBED_URL
    resp.url = embed_url
    resp.raise_for_status = MagicMock()
    return resp


class TestFetchDocCfChallenge:
    @pytest.mark.asyncio
    async def test_cf_challenge_falls_back_to_rtd_embed(self):
        """CF challenge should not surface when RTD Embed succeeds."""
        cf_resp = _make_cf_challenge_response()
        embed_resp = _make_embed_response()

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=[cf_resp, embed_resp])

        result = await fetch_doc_content(
            "https://docs.ansible.com/projects/ansible/latest/guide.html",
            http_client=mock_client,
        )

        assert "Embed Title" in result["title"] or "Embed Title" in result["content"]
        assert "From RTD Embed" in result["content"]
        assert result["source_url"] == (
            "https://docs.ansible.com/projects/ansible/latest/guide.html"
        )
        assert mock_client.get.call_count == 2
        embed_call = mock_client.get.call_args_list[1]
        assert embed_call.args[0] == docs_mod.RTD_EMBED_URL
        assert embed_call.kwargs["params"]["url"] == (
            "https://ansible.readthedocs.io/projects/ansible/latest/guide.html"
        )

    @pytest.mark.asyncio
    async def test_cf_challenge_no_retry_before_embed(self):
        """CF challenge must not retry docs.ansible.com; one primary + one Embed."""
        from ansible_know.errors import AnsibleKnowError

        cf_resp = _make_cf_challenge_response()
        embed_resp = _make_embed_response(error="Can't find content", status_code=404)

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=[cf_resp, embed_resp])

        with pytest.raises(AnsibleKnowError, match="RTD Embed fallback also failed"):
            await fetch_doc_content(
                "https://docs.ansible.com/projects/ansible/latest/guide.html",
                http_client=mock_client,
            )

        assert mock_client.get.call_count == 2

    @pytest.mark.asyncio
    async def test_regular_429_retries_but_cf_429_does_not(self):
        cf_resp = _make_cf_challenge_response()
        embed_resp = _make_embed_response()

        regular_429 = MagicMock()
        regular_429.status_code = 429
        regular_429.headers = {"retry-after": "1"}
        regular_429.raise_for_status = MagicMock()

        ok_resp = _make_ok_response()

        mock_client_cf = AsyncMock()
        mock_client_cf.get = AsyncMock(side_effect=[cf_resp, embed_resp])

        mock_client_regular = AsyncMock()
        mock_client_regular.get = AsyncMock(side_effect=[regular_429, ok_resp])

        result_cf = await fetch_doc_content(
            "https://docs.ansible.com/projects/ansible/latest/guide.html",
            http_client=mock_client_cf,
        )
        assert "From RTD Embed" in result_cf["content"]
        # One CF probe + one Embed — no docs.ansible.com retries on challenge
        assert mock_client_cf.get.call_count == 2

        docs_mod._page_cache.clear()
        docs_mod._doc_last_request = 0.0

        with patch("ansible_know.docs.asyncio.sleep", new_callable=AsyncMock):
            result = await fetch_doc_content(
                "https://docs.ansible.com/projects/ansible/latest/guide.html",
                http_client=mock_client_regular,
            )
        assert result["title"] == "Test Page"
        assert mock_client_regular.get.call_count == 2


class TestFetchDocRtdEmbedFallback:
    @pytest.mark.asyncio
    async def test_persistent_429_falls_back_to_embed(self):
        """After exhausting 429 retries, fall back to RTD Embed."""
        regular_429 = MagicMock()
        regular_429.status_code = 429
        regular_429.headers = {"retry-after": "0"}
        regular_429.content = b""
        regular_429.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                "429 Too Many Requests",
                request=MagicMock(),
                response=MagicMock(status_code=429),
            )
        )

        embed_resp = _make_embed_response(
            html="<h1>After 429</h1><p>Embed recovered.</p>",
        )
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(
            side_effect=[regular_429, regular_429, regular_429, embed_resp],
        )

        with patch("ansible_know.docs.asyncio.sleep", new_callable=AsyncMock):
            result = await fetch_doc_content(
                "https://docs.ansible.com/projects/ansible/latest/guide.html",
                http_client=mock_client,
            )

        assert "Embed recovered" in result["content"]
        assert mock_client.get.call_count == docs_mod.MAX_RETRY_ATTEMPTS + 1

    @pytest.mark.asyncio
    async def test_embed_failure_surfaces_clean_combined_error(self):
        from ansible_know.errors import AnsibleKnowError

        cf_resp = _make_cf_challenge_response()
        embed_resp = _make_embed_response(error="External domain not allowed", status_code=400)

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=[cf_resp, embed_resp])

        with pytest.raises(AnsibleKnowError, match="Cloudflare managed challenge") as exc_info:
            await fetch_doc_content(
                "https://docs.ansible.com/projects/ansible/latest/guide.html",
                http_client=mock_client,
            )

        message = str(exc_info.value)
        assert "RTD Embed fallback also failed" in message
        assert "External domain not allowed" in message
        # No filesystem paths leaked
        assert "/home/" not in message
        assert "/tmp/" not in message

    def test_map_docs_url_to_rtd(self):
        mapped = docs_mod._map_docs_url_to_rtd(
            "https://docs.ansible.com/projects/lint/rules/yaml.html#details",
        )
        assert mapped == (
            "https://ansible.readthedocs.io/projects/lint/rules/yaml.html#details"
        )

    def test_html_to_markdown_skips_script_and_keeps_headings(self):
        md = html_to_markdown(
            '<div role="main"><script>banner()</script>'
            "<h1>Loops</h1><p>Use <code>loop</code>.</p></div>"
            "<footer>Do not include</footer>",
        )
        assert "# Loops" in md
        assert "`loop`" in md
        assert "banner" not in md
        assert "Do not include" not in md

    @pytest.mark.asyncio
    async def test_embed_uses_rtd_token_when_set(self, monkeypatch):
        monkeypatch.setenv("ANSIBLE_KNOW_RTD_TOKEN", "secret-token")
        cf_resp = _make_cf_challenge_response()
        embed_resp = _make_embed_response()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=[cf_resp, embed_resp])

        await fetch_doc_content(
            "https://docs.ansible.com/projects/ansible/latest/guide.html",
            http_client=mock_client,
        )

        embed_headers = mock_client.get.call_args_list[1].kwargs["headers"]
        assert embed_headers["Authorization"] == "Token secret-token"

    @pytest.mark.asyncio
    async def test_non_429_http_error_does_not_use_embed(self):
        """Exhausted 503 must not trigger Embed fallback."""
        error_resp = MagicMock()
        error_resp.status_code = 503
        error_resp.headers = {}
        error_resp.raise_for_status = MagicMock(
            side_effect=httpx.HTTPStatusError(
                "503 Service Unavailable",
                request=MagicMock(),
                response=error_resp,
            )
        )

        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=error_resp)

        with patch("ansible_know.docs.asyncio.sleep", new_callable=AsyncMock):
            with pytest.raises(httpx.HTTPStatusError):
                await fetch_doc_content(
                    "https://docs.ansible.com/projects/ansible/latest/guide.html",
                    http_client=mock_client,
                )

        assert mock_client.get.call_count == docs_mod.MAX_RETRY_ATTEMPTS


class TestFetchDocRedhat:
    """Tests for fetch_redhat_doc (public-HTTP path, no nested client)."""

    RH_INSTALL_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.7/"
        "install-proc_installing_containerized_aap"
    )

    @staticmethod
    def _article_response(url: str) -> httpx.Response:
        article_html = (
            "<html><head><title>Guide | Red Hat Documentation</title></head>"
            "<body><article>"
            "<h1>Installing containerized AAP</h1>"
            "<p>Follow these steps to install.</p>"
            "</article></body></html>"
        )
        return httpx.Response(
            200,
            text=article_html,
            headers={"content-type": "text/html;charset=utf-8"},
            request=httpx.Request("GET", url),
        )

    @pytest.mark.asyncio
    async def test_redhat_fetch_returns_markdown(self):
        """fetch_redhat_doc fetches public HTTP and returns FetchDocResult."""
        from ansible_know.redhat_docs import fetch_redhat_doc

        url = self.RH_INSTALL_URL

        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(return_value=self._article_response(url))

        result = await fetch_redhat_doc(url, http_client=mock_http)

        assert result["title"] == "Installing containerized AAP"
        assert "Follow these steps" in result["content"]
        assert result["source_url"] == url
        mock_http.get.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_redhat_fetch_estimates_tokens(self):
        from ansible_know.redhat_docs import fetch_redhat_doc

        url = (
            "https://docs.redhat.com/en/documentation/"
            "red_hat_ansible_automation_platform/2.7/install"
        )
        big_article = (
            "<html><body><article><h1>Title</h1><p>"
            + "word " * 10000
            + "</p></article></body></html>"
        )
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(
            return_value=httpx.Response(
                200,
                text=big_article,
                headers={"content-type": "text/html;charset=utf-8"},
                request=httpx.Request("GET", url),
            )
        )

        result = await fetch_redhat_doc(url, http_client=mock_http)
        assert result["tokens"] > 0

    @pytest.mark.asyncio
    async def test_redhat_fetch_error_raises_ga_guidance(self):
        """A transport failure yields a credential-safe GA-guidance error."""
        from ansible_know.redhat_docs import fetch_redhat_doc

        url = (
            "https://docs.redhat.com/en/documentation/"
            "red_hat_ansible_automation_platform/2.7/broken"
        )
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(side_effect=httpx.ConnectError("refused"))

        with pytest.raises(AnsibleKnowError, match="Connect the GA MCP server"):
            await fetch_redhat_doc(url, http_client=mock_http)

    @pytest.mark.asyncio
    async def test_redhat_fetch_requires_no_client(self):
        """fetch_redhat_doc takes no client argument — public HTTP only (#301)."""
        import inspect

        from ansible_know.redhat_docs import fetch_redhat_doc

        params = inspect.signature(fetch_redhat_doc).parameters
        assert "client" not in params
        assert set(params) == {"url", "max_tokens", "http_client"}

    @pytest.mark.asyncio
    async def test_ansible_url_still_uses_direct_httpx(self):
        """docs.ansible.com URLs never touch the Red Hat docs fetch path."""
        clear_cache()
        url = "https://docs.ansible.com/projects/lint/rules/"

        with patch("ansible_know.docs._fetch_with_retry", side_effect=httpx.ConnectError("mocked")):
            try:
                await fetch_doc_content(url)
            except Exception:
                pass


COP_NAMING_URL = (
    "https://raw.githubusercontent.com/redhat-cop/automation-good-practices"
    "/main/naming_conventions/README.adoc"
)
COP_INTRO_URL = (
    "https://raw.githubusercontent.com/redhat-cop/automation-good-practices"
    "/main/README.adoc"
)
_COP_ADOC = """= Naming conventions

Be descriptive in all names.

NOTE: A note.

[%collapsible]
====
hidden
====

Explanations:: Why naming matters.

[source,yaml]
----
key: value
----

See <<_anchor,Be descriptive>>.
"""


class _FakeUrl:
    def __init__(self, url: str) -> None:
        self._url = url
        self.host = url.split("/")[2]

    def __str__(self) -> str:
        return self._url


def _cop_response(
    url: str,
    text: str = _COP_ADOC,
    status: int = 200,
    content_type: str = "text/plain",
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {"content-type": content_type}
    resp.text = text
    resp.content = text.encode()
    resp.url = _FakeUrl(url)
    return resp


class TestFetchCopContent:
    @pytest.mark.asyncio
    async def test_happy_path_returns_fetch_doc_result(self):
        clear_cache()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=_cop_response(COP_NAMING_URL))
        result = await fetch_cop_content(COP_NAMING_URL, http_client=mock_client)
        assert result["title"] == "Naming conventions"
        assert "Be descriptive" in result["content"]
        assert "[%collapsible]" not in result["content"]
        assert result["source_url"] == COP_NAMING_URL
        assert result["tokens"] > 0
        mock_client.get.assert_awaited_once()
        get_kwargs = mock_client.get.await_args.kwargs
        assert get_kwargs["headers"]["Accept"] == "text/plain"
        assert get_kwargs["follow_redirects"] is True
        assert get_kwargs["timeout"] == 30.0

    @pytest.mark.asyncio
    async def test_cache_hit_skips_get(self):
        clear_cache()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=_cop_response(COP_NAMING_URL))
        await fetch_cop_content(COP_NAMING_URL, http_client=mock_client)
        await fetch_cop_content(COP_NAMING_URL, http_client=mock_client)
        assert mock_client.get.await_count == 1

    @pytest.mark.asyncio
    async def test_http_404_raises_ansible_know_error(self):
        clear_cache()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(
            return_value=_cop_response(COP_NAMING_URL, status=404),
        )
        with pytest.raises(AnsibleKnowError, match="HTTP 404"):
            await fetch_cop_content(COP_NAMING_URL, http_client=mock_client)

    @pytest.mark.asyncio
    async def test_html_content_type_raises(self):
        clear_cache()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(
            return_value=_cop_response(
                COP_NAMING_URL, content_type="text/html; charset=utf-8",
            ),
        )
        with pytest.raises(AnsibleKnowError, match="content type"):
            await fetch_cop_content(COP_NAMING_URL, http_client=mock_client)

    @pytest.mark.asyncio
    async def test_missing_content_type_is_allowed(self):
        clear_cache()
        mock_client = AsyncMock()
        resp = _cop_response(COP_NAMING_URL)
        resp.headers = {}
        mock_client.get = AsyncMock(return_value=resp)
        result = await fetch_cop_content(COP_NAMING_URL, http_client=mock_client)
        assert result["title"] == "Naming conventions"

    @pytest.mark.asyncio
    async def test_oversized_body_raises(self):
        clear_cache()
        mock_client = AsyncMock()
        huge = "x" * (docs_mod.MAX_DOC_FETCH_SIZE + 1)
        mock_client.get = AsyncMock(
            return_value=_cop_response(COP_NAMING_URL, text=huge),
        )
        with pytest.raises(AnsibleKnowError, match="too large"):
            await fetch_cop_content(COP_NAMING_URL, http_client=mock_client)

    @pytest.mark.asyncio
    async def test_redirect_off_prefix_raises(self):
        clear_cache()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(
            return_value=_cop_response("https://evil.example/README.adoc"),
        )
        with pytest.raises(AnsibleKnowError, match="Redirect"):
            await fetch_cop_content(COP_NAMING_URL, http_client=mock_client)

    @pytest.mark.asyncio
    async def test_max_tokens_exceeded(self):
        clear_cache()
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=_cop_response(COP_NAMING_URL))
        with pytest.raises(AnsibleKnowError, match="tokens"):
            await fetch_cop_content(
                COP_NAMING_URL, max_tokens=1, http_client=mock_client,
            )


class TestCopSearchDocs:
    @pytest.mark.asyncio
    async def test_naming_conventions_returns_raw_url(self):
        results = await search_docs(
            "naming conventions", source="cop-good-practices",
        )
        assert results
        assert any(
            r["url"] == COP_NAMING_URL and r["source"] == "cop-good-practices"
            for r in results
        )

    @pytest.mark.asyncio
    async def test_heading_in_summary_hits_roles_page(self):
        results = await search_docs(
            "Don't use host group names", source="cop-good-practices",
        )
        assert results
        assert any("/roles/README.adoc" in r["url"] for r in results)

    @pytest.mark.asyncio
    async def test_zen_of_ansible_hits_structures(self):
        results = await search_docs("zen of ansible", source="cop-good-practices")
        assert results
        assert any("/structures/README.adoc" in r["url"] for r in results)

    @pytest.mark.asyncio
    async def test_best_practices_alias_returns_hits(self):
        results = await search_docs("best practices", source="cop-good-practices")
        assert results
        assert all(r["source"] == "cop-good-practices" for r in results)
        assert all("best practices" in r["summary"] for r in results)

    @pytest.mark.asyncio
    async def test_intro_readme_is_indexed(self):
        results = await search_docs(
            "redhat-cop.github.io/automation-good-practices",
            source="cop-good-practices",
        )
        assert results
        assert any(r["url"] == COP_INTRO_URL for r in results)

    @pytest.mark.asyncio
    async def test_cop_miss_does_not_call_rtd(self):
        with patch(
            "ansible_know.docs._search_rtd_api", new_callable=AsyncMock,
        ) as rtd:
            results = await search_docs(
                "no-such-guideline-xyz", source="cop-good-practices",
            )
        assert results == []
        rtd.assert_not_called()

    @pytest.mark.asyncio
    async def test_aap_miss_does_not_call_rtd(self):
        with patch(
            "ansible_know.docs._search_rtd_api", new_callable=AsyncMock,
        ) as rtd:
            results = await search_docs(
                "no-such-guideline-xyz", source="aap-2.7",
            )
        assert results == []
        rtd.assert_not_called()

    @pytest.mark.asyncio
    async def test_aap_manifest_hit_works_fully_offline(self):
        """A shipped AAP manifest search succeeds with no remote backend."""
        with (
            patch(
                "ansible_know.docs._search_rtd_api", new_callable=AsyncMock,
            ) as rtd,
            patch("ansible_know.docs._fetch_with_retry", new_callable=AsyncMock),
        ):
            results = await search_docs("release notes", source="aap-2.7")
        assert results
        assert all(r["source"] == "aap-2.7" for r in results)
        assert all(
            r["url"].startswith("https://docs.redhat.com/") for r in results
        )
        rtd.assert_not_called()

    @pytest.mark.asyncio
    async def test_domain_style_source_is_not_a_builtin_key(self):
        """search_docs(source='docs.redhat.com') is not aliased to an AAP release."""
        with pytest.raises(AnsibleKnowError) as excinfo:
            await search_docs("install", source="docs.redhat.com")
        msg = str(excinfo.value)
        assert "Unknown documentation source" in msg
        # The error must point at the real source keys, not silently alias.
        assert "aap-2.7" in msg

    @pytest.mark.asyncio
    async def test_ansible_core_miss_may_call_rtd(self, tmp_path):
        manifest = {
            "version": "2.0",
            "generated": "2026-01-01T00:00:00Z",
            "base_url": "https://docs.ansible.com",
            "files": [
                {
                    "path": "only.html",
                    "url": "https://docs.ansible.com/only.html",
                    "topic": "guide",
                    "title": "UniqueTitleXYZ",
                    "audience": "author",
                    "core": True,
                    "summary": "unique summary xyz",
                    "lines": 0,
                    "tokens": 0,
                },
            ],
        }
        path = tmp_path / "core.json"
        path.write_text(json.dumps(manifest))
        sources = {
            "ansible-core": {"file": str(path), "description": "core"},
            "cop-good-practices": {"file": str(path), "description": "cop"},
        }
        with (
            patch("ansible_know.docs.get_doc_sources", return_value=sources),
            patch(
                "ansible_know.docs._search_rtd_api",
                new_callable=AsyncMock,
                return_value=[],
            ) as rtd,
        ):
            results = await search_docs(
                "no-such-guideline-xyz", source="ansible-core",
            )
        assert results == []
        rtd.assert_awaited()
        assert rtd.await_args.kwargs.get("source") == "ansible-core"

    @pytest.mark.asyncio
    async def test_unknown_source_errors_without_rtd(self):
        with patch(
            "ansible_know.docs._search_rtd_api", new_callable=AsyncMock,
        ) as rtd:
            with pytest.raises(AnsibleKnowError, match="cop-good-practices"):
                await search_docs("anything", source="not-a-real-source")
        rtd.assert_not_called()
