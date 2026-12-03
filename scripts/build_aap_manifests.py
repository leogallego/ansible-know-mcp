"""Build AAP documentation manifests from saved Red Hat docs landing pages.

The nested Red Hat Documentation MCP client was removed (#301) and the GA
docs-mcp endpoint requires OAuth, so landing pages are captured once per AAP
version by a maintainer: open the landing page in a signed-out browser
(docs.redhat.com serves it anonymously to real browsers; its CDN rejects
plain HTTP clients), then "Save Page As" (HTML only) to a local file.

This script parses each saved page's embedded ``__NUXT_DATA__`` payload (a
flat devalue-style serialization in which object values are integer
references into a slot array), extracts the structured guide list from
``categoryTitles``, and outputs v2.0 manifest JSON files.

Manifest ``url`` values are HTTP-canonical for clients (docs.redhat.com):
AAP 2.6/2.7 prefer bare modular slugs (``/{version}/{slug}``) after HTTP
verification; other entries keep the relative ``/documentation/...`` path
resolved against docs.redhat.com. The runtime ``fetch_doc`` public-HTTP
fetch with its ``/html/`` rewrite remains a safety net.

Usage:
    .venv/bin/python scripts/build_aap_manifests.py 2.7=page.html 2.6=... 2.5=...

Each argument is ``VERSION=PATH``; a bare ``PATH`` whose filename contains
the version (e.g. ``aap-2.7.html``) also works. Only the versions supplied
are rebuilt. Outputs to src/ansible_know/data/aap_{25,26,27}_manifest.json.
Guide-URL canonicalization performs plain HTTP GETs against docs.redhat.com;
when those are rejected (e.g. CDN bot protection), the pre-canonical URL is
kept and a warning is logged.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx

from ansible_know.config import USER_AGENT
from ansible_know.redhat_docs import (
    _alternate_redhat_doc_url,
    _html_looks_soft_404,
)

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

MANIFEST_VERSION = "2.0"
OUTPUT_DIR = Path(__file__).resolve().parent.parent / "src" / "ansible_know" / "data"

AAP_BASE_URL = "https://docs.redhat.com/en/documentation/red_hat_ansible_automation_platform"

AAP_VERSIONS = {
    "2.5": {"landing": f"{AAP_BASE_URL}/2.5", "output": "aap_25_manifest.json"},
    "2.6": {"landing": f"{AAP_BASE_URL}/2.6", "output": "aap_26_manifest.json"},
    "2.7": {"landing": f"{AAP_BASE_URL}/2.7", "output": "aap_27_manifest.json"},
}

# Versions that serve modular guides at bare ``/{version}/{slug}`` URLs.
_BARE_SLUG_VERSIONS = frozenset({"2.6", "2.7"})

_RH_DOC_BASE = "https://docs.redhat.com"
_RH_DOC_HOST = "docs.redhat.com"

CATEGORY_TOPIC_MAP = {
    "what's new": "whats_new",
    "technology preview": "tech_preview",
    "get started": "get_started",
    "plan": "plan",
    "install": "install",
    "extend": "extend",
    "upgrade": "upgrade",
    "migrate": "migrate",
    "secure": "security",
    "administer": "admin",
    "develop": "develop",
    "configure": "configure",
    "integrate": "integrate",
    "observe": "observability",
    "optimize": "performance",
    "troubleshoot": "troubleshoot",
    "reference": "reference",
    "download pdf": "reference",
    "discover": "overview",
}

CORE_TOPICS = frozenset({
    "install", "configure", "upgrade", "troubleshoot", "get_started",
    "admin", "security", "overview",
})

SKIP_CATEGORIES = frozenset({"download pdf"})

_HTML_TITLE_RE = re.compile(r"<title[^>]*>([^<]+)</title>", re.IGNORECASE)
_NUXT_DATA_RE = re.compile(
    r"<script[^>]*\bid=[\"']__NUXT_DATA__[\"'][^>]*>(.*?)</script>",
    re.DOTALL | re.IGNORECASE,
)
_VERSION_FROM_FILENAME_RE = re.compile(r"2[._-]?([567])")
_VERIFY_CONCURRENCY = 8
# Significant token length for title≈name overlap (reject mis-redirects).
_TITLE_TOKEN_MIN_LEN = 4
_TITLE_MATCH_RATIO = 0.4


# ---------------------------------------------------------------------------
# Saved-page parsing: Nuxt __NUXT_DATA__ flat devalue-style decoding
# ---------------------------------------------------------------------------

def extract_nuxt_payload(html: str) -> list[object]:
    """Extract and parse the ``__NUXT_DATA__`` JSON payload from saved HTML."""
    match = _NUXT_DATA_RE.search(html)
    if match is None:
        raise ValueError(
            "Saved page contains no __NUXT_DATA__ payload — was the landing "
            "page saved from docs.redhat.com with 'Save Page As' (HTML)?"
        )
    try:
        blob = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise ValueError(f"__NUXT_DATA__ payload is not valid JSON: {exc}") from exc
    if not isinstance(blob, list):
        raise ValueError("__NUXT_DATA__ payload is not a slot array")
    return blob


def _decode_devalue_slot(
    blob: list[object], index: int, memo: dict[int, object]
) -> object:
    """Resolve one slot of a Nuxt flat devalue-style payload.

    Format (as served by docs.redhat.com): the payload is a flat JSON array;
    dict values are integer references to slots; list elements are integer
    references (or inline strings/booleans); ``["Tag", index]`` pairs are
    reactive wrappers around the referenced slot; primitives live in slots.
    Cycles are handled via *memo*.
    """
    if index in memo:
        return memo[index]
    value = blob[index]

    if isinstance(value, dict):
        out: dict = {}
        memo[index] = out
        for key, ref in value.items():
            if isinstance(ref, int):
                out[key] = _decode_devalue_slot(blob, ref, memo)
            elif (
                isinstance(ref, list) and len(ref) == 2
                and isinstance(ref[0], str) and isinstance(ref[1], int)
            ):
                out[key] = _decode_devalue_slot(blob, ref[1], memo)
            else:
                out[key] = ref
        return out

    if isinstance(value, list):
        # Reactive wrapper tags, e.g. ["ShallowReactive", 3].
        if (
            len(value) == 2 and isinstance(value[0], str)
            and isinstance(value[1], int)
        ):
            return _decode_devalue_slot(blob, value[1], memo)
        out_list: list = []
        memo[index] = out_list
        for element in value:
            if isinstance(element, int):
                out_list.append(_decode_devalue_slot(blob, element, memo))
            elif (
                isinstance(element, list) and len(element) == 2
                and isinstance(element[0], str) and isinstance(element[1], int)
            ):
                out_list.append(_decode_devalue_slot(blob, element[1], memo))
            else:
                out_list.append(element)
        return out_list

    return value  # str / int / bool / None stored in the slot


def _decode_devalue_value(
    blob: list[object], value: object, memo: dict[int, object]
) -> object:
    """Decode a value that is stored inline in the payload (not a slot)."""
    if isinstance(value, int):
        return _decode_devalue_slot(blob, value, memo)
    if isinstance(value, list) and (
        len(value) == 2 and isinstance(value[0], str) and isinstance(value[1], int)
    ):
        return _decode_devalue_slot(blob, value[1], memo)
    return value


def extract_landing(blob: list[object]) -> dict[str, object]:
    """Locate and decode the landing-page object (the dict with categoryTitles)."""
    for index, value in enumerate(blob):
        if isinstance(value, dict) and "categoryTitles" in value:
            decoded = _decode_devalue_slot(blob, index, {})
            if not isinstance(decoded, dict):
                raise ValueError("Decoded landing payload is not an object")
            return decoded
    raise ValueError(
        "No landing object with categoryTitles found in the saved page payload"
    )


def parse_landing_from_saved_html(html: str) -> dict:
    """Full pipeline: saved landing HTML → decoded landing dict.

    Entry ``url`` values are absolutized against docs.redhat.com (the site
    serves relative ``/documentation/...`` paths in its payload).
    """
    blob = extract_nuxt_payload(html)
    landing = extract_landing(blob)

    category_titles = landing.get("categoryTitles")
    if not isinstance(category_titles, dict) or not category_titles:
        raise ValueError("Landing payload has no categoryTitles data")

    for block in category_titles.values():
        if not isinstance(block, dict):
            continue
        for entry in block.get("titles", []):
            if not isinstance(entry, dict):
                continue
            url = (entry.get("url") or "").strip()
            if url.startswith("/en/"):
                entry["url"] = _RH_DOC_BASE + url
            elif url.startswith("/"):
                # The site serves relative /documentation/... paths; the
                # canonical public form (and the shipped-manifest form)
                # includes the /en/ locale segment.
                entry["url"] = _RH_DOC_BASE + "/en" + url
            elif url and not url.startswith("http"):
                entry["url"] = _RH_DOC_BASE + "/en/" + url
    return landing


# ---------------------------------------------------------------------------
# Entry building and HTTP canonicalization (unchanged from the MCP era)
# ---------------------------------------------------------------------------

def _candidate_urls(url: str, version: str) -> list[str]:
    """Return ordered HTTP URL candidates for a landing-page guide URL.

    2.6/2.7: prefer bare slug (strip one ``/html/`` or ``/html-single/``),
    then the original URL. Other versions: keep the original URL only.
    """
    original = url.strip()
    if version not in _BARE_SLUG_VERSIONS:
        return [original]

    bare = _alternate_redhat_doc_url(original)
    if bare and bare != original:
        return [bare, original]
    return [original]


def _extract_html_title(html: str) -> str:
    """Return the first HTML ``<title>`` text, collapsed whitespace."""
    match = _HTML_TITLE_RE.search(html[:50_000])
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip()


def _title_matches_name(title: str, name: str) -> bool:
    """Return True when enough significant name tokens appear in the title.

    Used to reject mis-redirects (seen on some AAP 2.6 ``/html/`` links)
    where HTTP 200 is not enough. Title-mismatched bare slugs are never
    preferred over the original landing URL (see ``_resolve_http_canonical_url``).
    """
    if not title or not name:
        return False
    tokens = [
        tok.lower()
        for tok in re.findall(r"[a-zA-Z0-9]+", name)
        if len(tok) >= _TITLE_TOKEN_MIN_LEN
    ]
    if not tokens:
        return True
    title_l = title.lower()
    hits = sum(1 for tok in tokens if tok in title_l)
    return (hits / len(tokens)) >= _TITLE_MATCH_RATIO


def _response_is_usable(resp: httpx.Response) -> bool:
    """True when the response is HTTP 200 on docs.redhat.com and not soft-404."""
    if resp.status_code != 200:
        return False
    if resp.url.host != _RH_DOC_HOST:
        return False
    return not _html_looks_soft_404(resp.text)


async def _verify_url(
    client: httpx.AsyncClient,
    url: str,
    name: str,
) -> tuple[bool, bool]:
    """GET *url*; return ``(usable, title_matches)``."""
    try:
        resp = await client.get(url, follow_redirects=True, timeout=30.0)
    except httpx.HTTPError as exc:
        logger.warning("HTTP verify failed for %s: %s", url, exc)
        return False, False

    if resp.url.host != _RH_DOC_HOST:
        logger.warning(
            "Rejecting redirect off docs.redhat.com for %s -> %s",
            url,
            resp.url,
        )
        return False, False

    if not _response_is_usable(resp):
        return False, False

    title = _extract_html_title(resp.text)
    return True, _title_matches_name(title, name)


async def _resolve_http_canonical_url(
    client: httpx.AsyncClient,
    url: str,
    version: str,
    name: str,
    sem: asyncio.Semaphore,
) -> str:
    """Pick the first title-matched candidate; else keep the landing URL.

    Bare slugs are stored only when HTTP-usable *and* title≈landing name.
    Title-mismatched bare URLs are never preferred over the original landing
    URL (avoids shipping mis-redirect targets as "canonical").
    """
    original = url.strip()
    candidates = _candidate_urls(url, version)
    soft_accept_original: str | None = None

    async with sem:
        for candidate in candidates:
            usable, title_ok = await _verify_url(client, candidate, name)
            if not usable:
                continue
            if title_ok:
                if candidate != original:
                    logger.info("Canonicalized %s -> %s", original, candidate)
                return candidate
            if candidate == original:
                soft_accept_original = candidate

    if soft_accept_original is not None:
        return soft_accept_original

    logger.warning("Keeping unverified landing URL for %s: %s", name or "?", original)
    return original


async def _canonicalize_entries(
    entries: list[dict],
    version: str,
) -> list[dict]:
    """Resolve each entry URL to an HTTP-canonical form.

    For AAP 2.6/2.7, returns a new list of entry dicts with verified URLs.
    For other versions, returns *entries* unchanged (no network).
    """
    if version not in _BARE_SLUG_VERSIONS:
        return entries

    headers = {
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "User-Agent": USER_AGENT,
    }
    sem = asyncio.Semaphore(_VERIFY_CONCURRENCY)
    async with httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(30.0)) as client:
        resolved = await asyncio.gather(
            *(
                _resolve_http_canonical_url(
                    client,
                    entry["url"],
                    version,
                    entry.get("title", ""),
                    sem,
                )
                for entry in entries
            )
        )

    out = []
    for entry, url in zip(entries, resolved, strict=True):
        updated = dict(entry)
        updated["url"] = url
        out.append(updated)
    return out


def _build_manifest_entries(landing: dict, version: str) -> list[dict]:
    """Convert landing page categoryTitles to manifest file entries."""
    entries = []
    category_titles = landing.get("categoryTitles", {})

    for category, block in category_titles.items():
        category_lower = category.strip().lower()
        if category_lower in SKIP_CATEGORIES:
            continue

        topic = CATEGORY_TOPIC_MAP.get(category_lower, category_lower.replace(" ", "_"))

        for title_info in block.get("titles", []):
            url = title_info.get("url", "")
            name = title_info.get("name", "").strip()
            description = (title_info.get("description") or "").strip()

            if not url or "/documentation/" not in url:
                continue
            if urlparse(url.strip()).netloc != _RH_DOC_HOST:
                continue

            # URL is refined to HTTP-canonical form in build_one_manifest.
            entries.append({
                "url": url.strip(),
                "topic": topic,
                "title": name,
                "audience": "admin",
                "core": topic in CORE_TOPICS,
                "summary": description or name,
                "lines": 0,
                "tokens": 0,
                "aap_version": version,
            })

    return entries


def _product_label(landing: dict) -> str:
    """Human-readable product name from the decoded landing payload."""
    product = landing.get("product")
    if isinstance(product, dict):
        return str(product.get("name") or "unknown")
    if isinstance(product, str):
        return product
    return "unknown"


async def build_one_manifest(landing: dict, version: str, config: dict) -> None:
    """Build and write one AAP version manifest from a decoded landing dict."""
    logger.info("Product: %s, version: %s", _product_label(landing), version)

    entries = _build_manifest_entries(landing, version)
    logger.info("Found %d guide entries for AAP %s", len(entries), version)

    if not entries:
        raise ValueError(
            f"No guide entries parsed for AAP {version} — the saved page may "
            "be incomplete; re-save it from the landing page"
        )

    entries = await _canonicalize_entries(entries, version)
    bare = sum(1 for e in entries if "/html" not in e["url"])
    logger.info(
        "AAP %s URLs: %d bare-slug, %d with /html*",
        version,
        bare,
        len(entries) - bare,
    )

    manifest = {
        "version": MANIFEST_VERSION,
        "generated": datetime.now(timezone.utc).isoformat(),
        "base_url": config["landing"],
        "files": entries,
    }

    output_path = OUTPUT_DIR / config["output"]
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    logger.info("Wrote %s (%d entries)", output_path.name, len(entries))


def _parse_saved_arg(arg: str) -> tuple[str, Path]:
    """Parse a ``VERSION=PATH`` or bare-PATH (version from filename) argument."""
    if "=" in arg:
        version, _, path = arg.partition("=")
        version = version.strip()
        if version not in AAP_VERSIONS:
            raise ValueError(
                f"Unknown AAP version {version!r}; expected one of "
                f"{sorted(AAP_VERSIONS)}"
            )
        return version, Path(path.strip())
    path = Path(arg.strip())
    match = _VERSION_FROM_FILENAME_RE.search(path.name)
    if match is None:
        raise ValueError(
            f"Cannot infer AAP version from filename {path.name!r}; "
            "use the VERSION=PATH form"
        )
    return f"2.{match.group(1)}", path


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Build AAP manifests from saved docs.redhat.com landing pages "
            "(save each landing page with a signed-out browser, then pass "
            "the saved HTML files as VERSION=PATH arguments)"
        ),
    )
    parser.add_argument(
        "saved_pages",
        nargs="+",
        metavar="VERSION=PATH",
        help="saved landing-page HTML for each AAP version, e.g. 2.7=page.html",
    )
    args = parser.parse_args(argv)

    try:
        saved = dict(_parse_saved_arg(arg) for arg in args.saved_pages)
    except ValueError as exc:
        parser.error(str(exc))

    for version, path in saved.items():
        html = path.read_text(encoding="utf-8", errors="replace")
        try:
            landing = parse_landing_from_saved_html(html)
        except ValueError as exc:
            raise SystemExit(f"AAP {version}: {exc}") from exc
        await build_one_manifest(landing, version, AAP_VERSIONS[version])

    logger.info("Done. Generated %d manifest files.", len(saved))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
