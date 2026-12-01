"""Build documentation manifests from objects.inv and sitemap sources.

This module is used at build time (CI) to generate the JSON manifest
files shipped in src/ansible_know/data/. It is not used at runtime.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from ansible_know.config import (
    AUDIENCE_MAP,
    CORE_PAGES,
    GUIDE_TOPIC_PREFIXES,
    PROJECT_BASE_URLS,
    USER_AGENT,
)
from ansible_know.docs import fetch_rtd_markdown
from ansible_know.errors import AnsibleKnowError
from ansible_know.retry import get_with_retries

logger = logging.getLogger("ansible_know.builder")

__all__ = [
    "build_ansible_core_manifest",
    "build_ecosystem_manifest",
    "fetch_objects_inv",
    "fetch_sitemap_urls",
    "filter_guide_pages",
    "write_manifest",
]

MANIFEST_VERSION = "2.0"


def filter_guide_pages(
    entries: list[dict[str, str]],
    topic_prefixes: set[str],
) -> list[dict[str, str]]:
    """Keep only entries whose first path segment matches a guide topic prefix."""
    result = []
    for entry in entries:
        name = entry.get("name", "")
        if "/" not in name:
            continue
        first_segment = name.split("/")[0]
        if first_segment in topic_prefixes:
            result.append(entry)
    return result


async def fetch_objects_inv(
    url: str,
    client: httpx.AsyncClient | None = None,
) -> list[dict[str, str]]:
    """Download and parse objects.inv, returning std:doc entries.

    Retries transient HTTP failures (429/5xx, honoring Retry-After) and
    transport errors with bounded backoff (#284). Raises
    AnsibleKnowError when attempts are exhausted. Pass ``client`` to
    reuse a shared client across an entire build run.
    """
    import sphobjinv as soi

    owned_client = client is None
    if owned_client:
        client = httpx.AsyncClient(
            timeout=30.0, headers={"User-Agent": USER_AGENT},
        )
    assert client is not None
    try:
        resp = await get_with_retries(
            client, url, logger=logger,
            context=f"objects.inv download ({url})",
        )
    finally:
        if owned_client:
            await client.aclose()

    inv = soi.Inventory(plaintext=soi.decompress(resp.content))
    entries = []
    for obj in inv.objects:
        if obj.domain == "std" and obj.role == "doc":
            entries.append({
                "name": obj.name,
                "display_name": obj.dispname if obj.dispname != "-" else obj.name,
                "uri": obj.uri,
            })
    return entries


async def fetch_sitemap_urls(
    sitemap_url: str,
    project_prefix: str,
    client: httpx.AsyncClient | None = None,
) -> list[str]:
    """Extract URLs from sitemap XML matching a project prefix.

    Same bounded-retry semantics as fetch_objects_inv (#284).
    """
    import defusedxml.ElementTree as ET

    owned_client = client is None
    if owned_client:
        client = httpx.AsyncClient(
            timeout=30.0, headers={"User-Agent": USER_AGENT},
        )
    assert client is not None
    try:
        resp = await get_with_retries(
            client, sitemap_url, logger=logger,
            context=f"sitemap download ({sitemap_url})",
        )
    finally:
        if owned_client:
            await client.aclose()

    root = ET.fromstring(resp.text)
    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    urls = []
    for loc in root.findall(".//sm:loc", ns):
        if loc.text:
            loc_path = urlparse(loc.text).path
            if loc_path == project_prefix or loc_path.startswith(project_prefix + "/"):
                urls.append(loc.text)
    return urls


async def _fetch_page_metadata(
    url: str,
    client: httpx.AsyncClient,
) -> dict[str, Any]:
    """Fetch a page via markdown endpoint and extract metadata."""
    try:
        content, title, tokens = await fetch_rtd_markdown(url, client)
    except httpx.HTTPError as exc:
        logger.warning("Failed to fetch %s: %s", url, exc)
        return {}
    except AnsibleKnowError as exc:
        logger.warning("Non-markdown response for %s: %s", url, exc)
        return {}

    # An empty-but-successful response (200 with empty/whitespace
    # cleaned content) is a failure, not metadata: returning a truthy
    # dict of empty strings and zero counts would defeat the
    # degraded-build guards downstream (#284 review).
    if not content.strip():
        logger.warning("Empty content for %s — treating as failed fetch", url)
        return {}

    lines = content.count("\n") + 1 if content else 0

    summary = ""
    first_para_start = content.find("\n\n")
    if first_para_start >= 0:
        first_para = content[first_para_start:].strip()
    else:
        first_newline = content.find("\n")
        first_para = content[first_newline + 1:].strip() if first_newline >= 0 else content.strip()
    if first_para:
        dot = first_para.find(". ")
        summary = (first_para[: dot + 1] if dot > 0 else first_para[:200]).strip()

    return {"title": title, "summary": summary, "lines": lines, "tokens": tokens}


async def build_ansible_core_manifest(
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Build the ansible-core manifest from objects.inv.

    Pass ``client`` to reuse a single shared client across an entire
    build run (#284); otherwise one is created and closed here.
    """
    base_url = PROJECT_BASE_URLS["ansible"]
    inv_url = f"{base_url}/objects.inv"

    raw_entries = await fetch_objects_inv(inv_url, client=client)
    guide_entries = filter_guide_pages(raw_entries, GUIDE_TOPIC_PREFIXES)

    if not guide_entries:
        raise AnsibleKnowError(
            f"objects.inv yielded no guide pages for {base_url} — "
            "refusing to build an empty manifest"
        )

    core_set = set(CORE_PAGES.get("ansible", []))
    files: list[dict[str, Any]] = []
    fetch_attempts = 0
    fetch_failures = 0

    owned_client = client is None
    if owned_client:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0),
            headers={"User-Agent": USER_AGENT},
        )
    assert client is not None
    try:
        for entry in guide_entries:
            name = entry["name"]
            path = f"{name}.html"
            topic = name.split("/")[0]

            file_entry: dict[str, Any] = {
                "path": path,
                "topic": topic,
                "title": entry["display_name"],
                "audience": AUDIENCE_MAP.get(topic, "both"),
                "core": path in core_set,
                "summary": "",
                "lines": 0,
                "tokens": 0,
            }

            if path in core_set:
                url = f"{base_url}/{path}"
                fetch_attempts += 1
                meta = await _fetch_page_metadata(url, client)
                if meta:
                    file_entry.update(meta)
                else:
                    fetch_failures += 1

            files.append(file_entry)
    finally:
        if owned_client:
            await client.aclose()

    # A mass page-fetch failure (WAF block, outage, rate limit that
    # survived retries) must abort the build — otherwise a silently
    # degraded manifest gets shipped (#284). Occasional failures are
    # tolerated; the metadata simply stays empty for those pages.
    if fetch_attempts and fetch_failures / fetch_attempts > 0.5:
        raise AnsibleKnowError(
            f"{fetch_failures}/{fetch_attempts} core-page fetches failed "
            f"for {base_url} — refusing to write a degraded manifest"
        )

    return {
        "version": MANIFEST_VERSION,
        "generated": datetime.now(timezone.utc).isoformat(),
        "base_url": base_url,
        "files": files,
    }


async def build_ecosystem_manifest(
    project_key: str,
    sitemap_url: str = "https://docs.ansible.com/ansible-sitemap.xml",
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Build a manifest for an ecosystem project from sitemap + markdown fetch.

    Pass ``client`` to reuse a single shared client across an entire
    build run (#284); otherwise one is created and closed here.
    """
    base_url = PROJECT_BASE_URLS[project_key]
    parsed = urlparse(base_url)
    prefix = parsed.path

    all_urls = await fetch_sitemap_urls(sitemap_url, prefix, client=client)
    if not all_urls:
        raise AnsibleKnowError(
            f"sitemap yielded no URLs for {base_url} — "
            "refusing to build an empty manifest"
        )
    core_set = set(CORE_PAGES.get(project_key, []))
    files: list[dict[str, Any]] = []
    fetch_attempts = 0
    fetch_failures = 0

    owned_client = client is None
    if owned_client:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0),
            headers={"User-Agent": USER_AGENT},
        )
    assert client is not None
    try:
        for url in all_urls:
            parsed_url = urlparse(url)
            path = parsed_url.path
            if prefix and path.startswith(prefix):
                path = path[len(prefix):]
            path = path.lstrip("/")

            fetch_attempts += 1
            meta = await _fetch_page_metadata(url, client)
            if not meta:
                fetch_failures += 1
            title = meta.get("title", "")
            if not title:
                title = path.rstrip("/").rsplit("/", 1)[-1].replace("-", " ").replace("_", " ").title()

            topic = path.split("/")[0] if "/" in path else "overview"

            files.append({
                "path": path,
                "topic": topic,
                "title": title,
                "audience": "author",
                "core": path in core_set or (path == "" and "" in core_set),
                "summary": meta.get("summary", ""),
                "lines": meta.get("lines", 0),
                "tokens": meta.get("tokens", 0),
            })
    finally:
        if owned_client:
            await client.aclose()

    if fetch_attempts and fetch_failures / fetch_attempts > 0.5:
        raise AnsibleKnowError(
            f"{fetch_failures}/{fetch_attempts} page fetches failed for "
            f"{base_url} — refusing to write a degraded manifest"
        )

    return {
        "version": MANIFEST_VERSION,
        "generated": datetime.now(timezone.utc).isoformat(),
        "base_url": base_url,
        "files": files,
    }


def write_manifest(manifest: dict[str, Any], output_path: Path) -> None:
    """Write a manifest dict to a JSON file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    logger.info("Wrote manifest: %s (%d entries)", output_path, len(manifest.get("files", [])))
