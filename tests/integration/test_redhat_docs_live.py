"""Integration tests for docs.redhat.com public-HTTP fetching.

These tests hit live docs.redhat.com over plain HTTP.
Skipped by default — run with: pytest --run-integration

Note: the docs.redhat.com CDN (Akamai) rejects some datacenter egress IPs
and non-browser TLS fingerprints with 403; failures here may reflect that
bot protection rather than a code defect (the runtime tool surfaces
GA-server guidance in that case).
"""

from __future__ import annotations

import pytest

from ansible_know.docs import search_docs
from ansible_know.redhat_docs import fetch_redhat_doc

pytestmark = [pytest.mark.integration, pytest.mark.network]


class TestSearchDocsAapLive:
    """Live tests for search_docs with AAP manifests."""

    @pytest.mark.asyncio
    async def test_search_aap_install(self):
        results = await search_docs("install", source="aap-2.7")
        assert len(results) > 0
        assert all(r["source"] == "aap-2.7" for r in results)


class TestFetchRedhatDocHttpLive:
    """Live public-HTTP fetch of AAP guide pages (no MCP, no client)."""

    @pytest.mark.asyncio
    async def test_aap27_guide_page_public_http(self):
        """Fetch an AAP 2.7 guide page via unauthenticated public HTTP."""
        url = (
            "https://docs.redhat.com/en/documentation/"
            "red_hat_ansible_automation_platform/2.7/"
            "install-proc_installing_containerized_aap"
        )

        result = await fetch_redhat_doc(url)
        assert result["title"]
        assert len(result["content"]) > 100
        assert "install" in result["content"].lower() or "install" in result["title"].lower()
