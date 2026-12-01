#!/usr/bin/env python3
"""Build all documentation manifests and write to src/ansible_know/data/.

#284: all manifests are built and validated BEFORE any file is written.
A failed or truncated rebuild aborts with the bundled manifests
untouched — a partially refreshed manifest set is never published.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

from ansible_know.manifest_builder import (
    build_ansible_core_manifest,
    build_ecosystem_manifest,
    write_manifest,
)

DATA_DIR = Path(__file__).resolve().parent.parent / "src" / "ansible_know" / "data"

ECOSYSTEM_PROJECTS = ["lint", "navigator", "builder", "creator", "molecule"]

PROJECT_MANIFEST_NAMES = {
    "ansible": "ansible_core_manifest.json",
    "lint": "ansible_lint_manifest.json",
    "navigator": "ansible_navigator_manifest.json",
    "builder": "ansible_builder_manifest.json",
    "creator": "ansible_creator_manifest.json",
    "molecule": "molecule_manifest.json",
}

# A rebuilt manifest smaller than this fraction of the currently bundled
# one signals upstream breakage (WAF block, sitemap truncation), not a
# real docs change. The rebuild is rejected and bundled files preserved.
MIN_SIZE_FRACTION = 0.5

# Test-injection point: maps project key -> async builder. Resolved at
# call time (see _get_builder) so patching either this dict or the
# underlying build functions works.
_BUILDERS: dict = {}


def _get_builder(project: str):
    """Resolve the builder for a project at call time.

    ``_BUILDERS`` entries (test injection) win; otherwise the module
    global for ansible-core or a closure over build_ecosystem_manifest.
    """
    if project in _BUILDERS:
        return _BUILDERS[project]

    if project == "ansible":
        return build_ansible_core_manifest

    async def _build():
        return await build_ecosystem_manifest(project)

    return _build


async def build_all_manifests(data_dir: Path) -> dict[str, dict]:
    """Build every manifest in memory and validate against bundled sizes.

    All builders share one HTTP client for the whole run (sequential
    requests, #284). Raises without writing anything if any build fails
    or a rebuild shrinks below MIN_SIZE_FRACTION of the currently
    bundled manifest.
    """
    import httpx

    from ansible_know.config import USER_AGENT

    manifests: dict[str, dict] = {}
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(30.0),
        headers={"User-Agent": USER_AGENT},
    ) as client:
        for project in ["ansible", *ECOSYSTEM_PROJECTS]:
            manifests[project] = await _get_builder(project)(client=client)

    for project, manifest in manifests.items():
        name = PROJECT_MANIFEST_NAMES[project]
        bundled = data_dir / name
        if bundled.exists():
            with open(bundled, encoding="utf-8") as f:
                bundled_count = len(json.load(f).get("files", []))
            rebuilt_count = len(manifest.get("files", []))
            if bundled_count > 0 and rebuilt_count < bundled_count * MIN_SIZE_FRACTION:
                raise RuntimeError(
                    f"Rebuilt {name} has {rebuilt_count} files but the bundled "
                    f"manifest has {bundled_count} — refusing to publish a "
                    "truncated manifest set (bundled files preserved)"
                )

    return manifests


def write_manifests(manifests: dict[str, dict], data_dir: Path) -> None:
    """Write validated manifests to disk. Only called after a full build."""
    for project, manifest in manifests.items():
        write_manifest(manifest, data_dir / PROJECT_MANIFEST_NAMES[project])


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    logger = logging.getLogger("build_manifests")

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    manifests = await build_all_manifests(DATA_DIR)
    write_manifests(manifests, DATA_DIR)

    for project, manifest in manifests.items():
        logger.info(
            "%s: %d entries", project, len(manifest.get("files", [])),
        )

    logger.info("Done. All manifests written to %s", DATA_DIR)


if __name__ == "__main__":
    asyncio.run(main())
