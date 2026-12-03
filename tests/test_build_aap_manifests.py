"""Tests for scripts/build_aap_manifests.py: saved-page devalue parsing and
URL canonicalization helpers (mocked httpx, no network)."""

from __future__ import annotations

import asyncio
import gzip
import importlib.util
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlparse

import httpx
import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_aap_manifests.py"
_SPEC = importlib.util.spec_from_file_location("build_aap_manifests", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
build_aap = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(build_aap)

AAP26_HTML = (
    "https://docs.redhat.com/en/documentation/"
    "red_hat_ansible_automation_platform/2.6/html/"
    "get_started-assembly_gs_platform_admin"
)
AAP26_BARE = (
    "https://docs.redhat.com/en/documentation/"
    "red_hat_ansible_automation_platform/2.6/"
    "get_started-assembly_gs_platform_admin"
)
AAP27_HTML = (
    "https://docs.redhat.com/en/documentation/"
    "red_hat_ansible_automation_platform/2.7/html/"
    "whats_new-overview_of_redhat_ansible_intro"
)
AAP27_BARE = (
    "https://docs.redhat.com/en/documentation/"
    "red_hat_ansible_automation_platform/2.7/"
    "whats_new-overview_of_redhat_ansible_intro"
)
AAP25_HTML = (
    "https://docs.redhat.com/en/documentation/"
    "red_hat_ansible_automation_platform/2.5/html/release_notes"
)


class TestCandidateUrls:
    def test_26_prefers_bare_then_original(self):
        assert build_aap._candidate_urls(AAP26_HTML, "2.6") == [AAP26_BARE, AAP26_HTML]

    def test_27_prefers_bare_then_original(self):
        assert build_aap._candidate_urls(AAP27_HTML, "2.7") == [AAP27_BARE, AAP27_HTML]

    def test_25_keeps_html_only(self):
        assert build_aap._candidate_urls(AAP25_HTML, "2.5") == [AAP25_HTML]

    def test_html_single_stripped_for_bare_versions(self):
        html_single = AAP26_HTML.replace("/html/", "/html-single/")
        bare = AAP26_BARE
        assert build_aap._candidate_urls(html_single, "2.6") == [bare, html_single]

    def test_already_bare_returns_single_candidate(self):
        assert build_aap._candidate_urls(AAP26_BARE, "2.6") == [AAP26_BARE]


class TestExtractNuxtPayload:
    def _saved_page(self) -> str:
        """Real docs.redhat.com landing payload (AAP 2.7, captured 2026-12-03)."""
        fixture = Path(__file__).parent / "data" / "aap27_landing_nuxt_payload.json.gz"
        payload = gzip.decompress(fixture.read_bytes()).decode("utf-8")
        return (
            "<html><head>"
            f"<script type=\"application/json\" id=\"__NUXT_DATA__\">{payload}</script>"
            "</head><body></body></html>"
        )

    def test_extracts_and_parses_payload(self):
        blob = build_aap.extract_nuxt_payload(self._saved_page())
        assert isinstance(blob, list) and len(blob) > 100

    def test_missing_payload_raises_value_error(self):
        with pytest.raises(ValueError, match="__NUXT_DATA__"):
            build_aap.extract_nuxt_payload("<html><body>nope</body></html>")

    def test_invalid_json_raises_value_error(self):
        html = (
            "<html><head><script id=\"__NUXT_DATA__\">not-json{</script></head></html>"
        )
        with pytest.raises(ValueError, match="not valid JSON"):
            build_aap.extract_nuxt_payload(html)

    def test_non_array_payload_raises_value_error(self):
        html = "<html><head><script id=\"__NUXT_DATA__\">{\"a\":1}</script></head></html>"
        with pytest.raises(ValueError, match="slot array"):
            build_aap.extract_nuxt_payload(html)


class TestParseLandingFromSavedHtml:
    """Decoding of the real captured landing payload into manifest-ready data."""

    def _landing(self):
        fixture = Path(__file__).parent / "data" / "aap27_landing_nuxt_payload.json.gz"
        payload = gzip.decompress(fixture.read_bytes()).decode("utf-8")
        html = (
            "<html><head>"
            f"<script type=\"application/json\" id=\"__NUXT_DATA__\">{payload}</script>"
            "</head><body></body></html>"
        )
        return build_aap.parse_landing_from_saved_html(html)

    def test_landing_structure(self):
        landing = self._landing()
        assert landing["product"]["name"] == "Red Hat Ansible Automation Platform"
        assert "Install" in landing["categoryTitles"]
        assert "Troubleshoot" in landing["categoryTitles"]

    def test_entry_shape_matches_mcp_era(self):
        landing = self._landing()
        entry = landing["categoryTitles"]["Install"]["titles"][0]
        assert {"name", "description", "url"} <= set(entry)
        assert entry["name"]
        assert entry["url"]

    def test_relative_urls_absolutized_with_en_locale(self):
        landing = self._landing()
        urls = [
            t["url"]
            for block in landing["categoryTitles"].values()
            for t in block.get("titles", [])
        ]
        assert urls
        for url in urls:
            if url.startswith("https://docs.redhat.com/"):
                parsed = urlparse(url)
                assert parsed.netloc == "docs.redhat.com"
                # Canonical form carries the /en/ locale segment.
                assert parsed.path.startswith("/en/") or not parsed.path.startswith(
                    "/documentation/"
                )

    def test_round_trip_against_shipped_manifest(self):
        """Memo requirement: parsed data reconciles with the shipped manifest.

        The live site evolves, so exact equality is not expected; the shipped
        entry set must remain a large subset (topics+titles overlap) and
        shared titles must keep byte-identical canonical URLs in the vast
        majority of cases.
        """
        landing = self._landing()
        entries = build_aap._build_manifest_entries(landing, "2.7")
        assert entries, "no entries parsed from fixture"

        shipped = json.loads(
            (Path(__file__).parents[1] / "src/ansible_know/data/aap_27_manifest.json")
            .read_text()
        )["files"]
        shipped_pairs = {(e["topic"], e["title"]) for e in shipped}
        parsed_pairs = {(e["topic"], e["title"]) for e in entries}
        overlap = len(parsed_pairs & shipped_pairs) / len(shipped_pairs)
        assert overlap >= 0.85, f"shipped-entry overlap dropped to {overlap:.2f}"

        # Shared titles: URLs must agree for the overwhelming majority —
        # the absolutization form (locale prefix) matches the shipped one.
        shipped_url_by_title = {e["title"]: e["url"] for e in shipped}
        shared = [
            e for e in entries
            if e["title"] in shipped_url_by_title
        ]
        same = sum(
            1 for e in shared if e["url"] == shipped_url_by_title[e["title"]]
        )
        assert shared
        assert same / len(shared) >= 0.85, (
            f"URL stability regressed: {same}/{len(shared)} match shipped"
        )

    def test_no_entries_raises_in_build(self):
        landing = {"categoryTitles": {"Empty": {"titles": []}}}
        import asyncio

        with pytest.raises(ValueError, match="No guide entries"):
            asyncio.run(
                build_aap.build_one_manifest(
                    landing, "2.7", {"landing": "x", "output": "y.json"}
                )
            )


class TestTitleMatchesName:
    def test_matching_title(self):
        title = (
            "Red Hat Ansible Automation Platform | 2.6 | "
            "Get started as a platform administrator | Red Hat Documentation"
        )
        assert build_aap._title_matches_name(title, "Get started as an administrator")

    def test_rejects_misredirect_title(self):
        title = (
            "Red Hat Ansible Automation Platform | 2.6 | "
            "New features and enhancements | Red Hat Documentation"
        )
        assert not build_aap._title_matches_name(title, "Get started as an administrator")

    def test_empty_name_tokens_vacuously_true(self):
        assert build_aap._title_matches_name("Anything", "AAP")


def _mock_response(
    *,
    url: str,
    status_code: int = 200,
    title: str = "Guide title | Red Hat Documentation",
    soft_404: bool = False,
) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.url = httpx.URL(url)
    if soft_404:
        resp.text = (
            "<html><head><title>Page not found | Red Hat Documentation</title></head>"
            "<body><h1>404: Page not found</h1></body></html>"
        )
    else:
        resp.text = f"<html><head><title>{title}</title></head><body><h1>Hi</h1></body></html>"
    return resp


class TestResolveHttpCanonicalUrl:
    @pytest.mark.asyncio
    async def test_prefers_verified_bare_slug(self):
        client = AsyncMock()
        client.get = AsyncMock(
            side_effect=[
                _mock_response(
                    url=AAP27_BARE,
                    title=(
                        "Red Hat Ansible Automation Platform | 2.7 | "
                        "Ansible Automation Platform release overview | Red Hat Documentation"
                    ),
                ),
            ]
        )
        result = await build_aap._resolve_http_canonical_url(
            client,
            AAP27_HTML,
            "2.7",
            "Ansible Automation Platform release overview",
            asyncio.Semaphore(1),
        )
        assert result == AAP27_BARE
        assert client.get.await_count == 1

    @pytest.mark.asyncio
    async def test_falls_back_when_bare_is_soft_404(self):
        client = AsyncMock()
        client.get = AsyncMock(
            side_effect=[
                _mock_response(url=AAP26_BARE, soft_404=True),
                _mock_response(
                    url=AAP26_HTML,
                    title=(
                        "Red Hat Ansible Automation Platform | 2.6 | "
                        "Get started as a platform administrator | Red Hat Documentation"
                    ),
                ),
            ]
        )
        result = await build_aap._resolve_http_canonical_url(
            client,
            AAP26_HTML,
            "2.6",
            "Get started as an administrator",
            asyncio.Semaphore(1),
        )
        assert result == AAP26_HTML
        assert client.get.await_count == 2

    @pytest.mark.asyncio
    async def test_rejects_bare_misredirect_then_accepts_original(self):
        """If bare mis-redirects (wrong title), keep looking at original."""
        client = AsyncMock()
        client.get = AsyncMock(
            side_effect=[
                _mock_response(
                    url="https://docs.redhat.com/en/documentation/"
                    "red_hat_ansible_automation_platform/2.6/whats_new-aap_26",
                    title=(
                        "Red Hat Ansible Automation Platform | 2.6 | "
                        "New features and enhancements | Red Hat Documentation"
                    ),
                ),
                _mock_response(
                    url=AAP26_HTML,
                    title=(
                        "Red Hat Ansible Automation Platform | 2.6 | "
                        "Get started as a platform administrator | Red Hat Documentation"
                    ),
                ),
            ]
        )
        result = await build_aap._resolve_http_canonical_url(
            client,
            AAP26_HTML,
            "2.6",
            "Get started as an administrator",
            asyncio.Semaphore(1),
        )
        assert result == AAP26_HTML

    @pytest.mark.asyncio
    async def test_title_mismatched_bare_keeps_original_when_html_unusable(self):
        """Bare wrong-title must not rewrite when original is soft-404."""
        client = AsyncMock()
        client.get = AsyncMock(
            side_effect=[
                _mock_response(
                    url="https://docs.redhat.com/en/documentation/"
                    "red_hat_ansible_automation_platform/2.6/whats_new-aap_26",
                    title=(
                        "Red Hat Ansible Automation Platform | 2.6 | "
                        "New features and enhancements | Red Hat Documentation"
                    ),
                ),
                _mock_response(url=AAP26_HTML, soft_404=True),
            ]
        )
        result = await build_aap._resolve_http_canonical_url(
            client,
            AAP26_HTML,
            "2.6",
            "Get started as an administrator",
            asyncio.Semaphore(1),
        )
        assert result == AAP26_HTML
        assert client.get.await_count == 2

    @pytest.mark.asyncio
    async def test_25_skips_network_via_canonicalize_entries(self):
        entries = [{
            "url": AAP25_HTML,
            "title": "Release notes",
            "topic": "whats_new",
        }]
        out = await build_aap._canonicalize_entries(entries, "2.5")
        assert out is entries
