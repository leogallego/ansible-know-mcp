"""Tests for scripts/build_docs_manifests.py atomic build/commit semantics.

#284: a failed or incomplete refresh must never partially overwrite the
bundled manifests — build everything first, validate, then write.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_docs_manifests.py"
_SPEC = importlib.util.spec_from_file_location("build_docs_manifests", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
build_mod = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(build_mod)

ALL_PROJECTS = ["ansible", *build_mod.ECOSYSTEM_PROJECTS]


def _manifest(files_count: int, generated: str = "2026-01-01T00:00:00Z"):
    return {
        "version": "2.0",
        "generated": generated,
        "base_url": "https://docs.example.com",
        "files": [
            {
                "path": f"page{i}.html",
                "topic": "guide",
                "title": f"Page {i}",
                "summary": "",
                "audience": "author",
                "core": False,
                "lines": 10,
                "tokens": 5,
            }
            for i in range(files_count)
        ],
    }


def _bundle(data_dir: Path, name: str, files_count: int) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / name).write_text(json.dumps(_manifest(files_count)))


class TestBuildAllManifests:
    @pytest.mark.asyncio
    async def test_build_failure_writes_nothing(self, tmp_path):
        """A failing build must leave every bundled manifest untouched."""
        _bundle(tmp_path, "ansible_core_manifest.json", 10)
        _bundle(tmp_path, "ansible_lint_manifest.json", 10)
        before = {
            p.name: p.read_text() for p in tmp_path.glob("*.json")
        }

        async def ok_core(client=None):
            return _manifest(12)

        async def fail_lint(client=None):
            raise RuntimeError("objects.inv unavailable")

        with patch.object(build_mod, "build_ansible_core_manifest", ok_core), \
             patch.dict(build_mod._BUILDERS, dict.fromkeys(build_mod.ECOSYSTEM_PROJECTS, fail_lint), clear=False):
            with pytest.raises(RuntimeError):
                await build_mod.build_all_manifests(tmp_path)

        after = {p.name: p.read_text() for p in tmp_path.glob("*.json")}
        assert after == before, "failed build must not touch bundled manifests"

    @pytest.mark.asyncio
    async def test_truncated_rebuild_rejected(self, tmp_path):
        """A rebuild far smaller than the bundled manifest must be rejected."""
        _bundle(tmp_path, "ansible_core_manifest.json", 10)

        async def truncated(client=None):
            return _manifest(3)

        with patch.object(build_mod, "build_ansible_core_manifest", truncated), \
             patch.dict(build_mod._BUILDERS, dict.fromkeys(build_mod.ECOSYSTEM_PROJECTS, truncated)):
            with pytest.raises(RuntimeError, match="truncated"):
                await build_mod.build_all_manifests(tmp_path)

        bundled = json.loads((tmp_path / "ansible_core_manifest.json").read_text())
        assert len(bundled["files"]) == 10, "bundled manifest must be preserved"

    @pytest.mark.asyncio
    async def test_successful_build_returns_all_manifests(self, tmp_path):
        _bundle(tmp_path, "ansible_core_manifest.json", 10)

        async def ok_core(client=None):
            return _manifest(11)

        async def ok_eco(client=None):
            return _manifest(20)

        with patch.object(build_mod, "build_ansible_core_manifest", ok_core), \
             patch.dict(build_mod._BUILDERS, dict.fromkeys(build_mod.ECOSYSTEM_PROJECTS, ok_eco)):
            manifests = await build_mod.build_all_manifests(tmp_path)

        assert manifests["ansible"]["version"] == "2.0"
        assert len(manifests["ansible"]["files"]) == 11
        # Exact key-set equality: a mutation returning only the ansible
        # manifest (silently skipping the ecosystem projects) must fail.
        assert set(manifests) == set(ALL_PROJECTS), (
            "every project's manifest must be present in the result"
        )


class TestMainEntryPoint:
    """The production entry point must route through build-then-write.

    #284 review: tests that call build_all_manifests() directly do not
    protect against a main() that writes eagerly per project, bypassing
    validation. These tests exercise main() itself.
    """

    @pytest.mark.parametrize("failing_project", ALL_PROJECTS)
    @pytest.mark.asyncio
    async def test_main_failure_at_any_position_writes_nothing(
        self, tmp_path, monkeypatch, failing_project,
    ):
        # Bundle all six real manifest names; main() must leave every
        # one byte-identical when any build fails.
        for name in build_mod.PROJECT_MANIFEST_NAMES.values():
            _bundle(tmp_path, name, 10)
        before = {p.name: p.read_text() for p in tmp_path.glob("*.json")}

        async def ok_builder(client=None):
            return _manifest(12)

        async def failing_builder(client=None):
            raise RuntimeError(f"{failing_project} build exploded")

        builders = {
            project: (failing_builder if project == failing_project else ok_builder)
            for project in ALL_PROJECTS
        }

        monkeypatch.setattr(build_mod, "DATA_DIR", tmp_path)
        with patch.dict(build_mod._BUILDERS, builders, clear=True):
            with pytest.raises(RuntimeError, match="exploded"):
                await build_mod.main()

        after = {p.name: p.read_text() for p in tmp_path.glob("*.json")}
        assert after == before, (
            f"failure at {failing_project} must write nothing"
        )

    @pytest.mark.asyncio
    async def test_main_success_writes_all_manifests(self, tmp_path, monkeypatch):
        for name in build_mod.PROJECT_MANIFEST_NAMES.values():
            _bundle(tmp_path, name, 10)

        async def ok_builder(client=None):
            return _manifest(12)

        monkeypatch.setattr(build_mod, "DATA_DIR", tmp_path)
        with patch.dict(build_mod._BUILDERS, dict.fromkeys(ALL_PROJECTS, ok_builder), clear=True):
            await build_mod.main()

        for name in build_mod.PROJECT_MANIFEST_NAMES.values():
            written = json.loads((tmp_path / name).read_text())
            assert len(written["files"]) == 12, f"{name} must be rewritten"


class TestWriteManifests:
    def test_write_manifests_writes_all(self, tmp_path):
        manifests = {
            "ansible": _manifest(5),
            "lint": _manifest(7),
            "navigator": _manifest(3),
            "builder": _manifest(2),
            "creator": _manifest(4),
            "molecule": _manifest(6),
        }
        build_mod.write_manifests(manifests, tmp_path)
        for key, name in build_mod.PROJECT_MANIFEST_NAMES.items():
            written = json.loads((tmp_path / name).read_text())
            assert len(written["files"]) == len(manifests[key]["files"]), (
                f"{key} must be written under {name}"
            )
