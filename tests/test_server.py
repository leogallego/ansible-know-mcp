"""Tests for ansible_know.server MCP tools."""

import asyncio
import json
import logging
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import httpx
import pytest

from ansible_know.errors import AnsibleKnowError
from tests.conftest import (
    SAMPLE_MODULE_DOC,
    SAMPLE_MODULE_LIST,
    SAMPLE_PLUGIN_DOC,
    SAMPLE_PLUGIN_LIST,
    SAMPLE_ROLE_DOC,
    SAMPLE_ROLE_LIST,
    sample_batch_module_docs,
)


@pytest.fixture(autouse=True)
def _clear_ansible_know_skills_path(monkeypatch):
    """Keep SKILLS_DIR monkeypatches effective; PATH would override them."""
    monkeypatch.delenv("ANSIBLE_KNOW_SKILLS_PATH", raising=False)


def _make_mock_ctx(state, shared, http_client=None):
    """Build a mock FastMCP Context with session-based state."""
    mock_ctx = MagicMock()
    sessions = MagicMock()
    sessions.get_or_create = AsyncMock(return_value=state)
    mock_ctx.lifespan_context = {
        "shared": shared,
        "sessions": sessions,
        "http_client": http_client,
    }
    mock_ctx.warning = AsyncMock()
    return mock_ctx


def _patch_local(monkeypatch, value: bool):
    """Patch the per-request local detector so tests don't need a live transport.

    _patch_local(mp, True) => proven local (stdio); _patch_local(mp, False) => remote/HTTP.
    """
    monkeypatch.setattr("ansible_know.server._is_local_request", lambda ctx=None: value)


@pytest.fixture
def mock_ansible_doc():
    with patch("ansible_know.parser._run_ansible_doc") as mock:
        yield mock


@pytest.fixture
def mock_doc_fetch(tmp_path):
    """Provide a file-based doc source for search tests."""
    import json as _json

    manifest = {
        "version": "2.0",
        "generated": "2026-01-01T00:00:00Z",
        "base_url": "https://example.com",
        "files": [
            {
                "path": "playbook.html",
                "topic": "playbooks",
                "title": "Playbook Guide",
                "summary": "How to write playbooks",
                "audience": "beginner",
                "core": True,
                "lines": 100,
            }
        ],
    }
    p = tmp_path / "test_manifest.json"
    p.write_text(_json.dumps(manifest))
    sources = {"ansible-core": {"file": str(p), "description": "Test"}}

    from ansible_know.docs import clear_cache
    clear_cache()
    with patch("ansible_know.docs.get_doc_sources", return_value=sources):
        yield
    clear_cache()


class TestSearchModulesTool:
    @pytest.mark.asyncio
    async def test_search_modules(self, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_LIST)
        from ansible_know.server import search_modules
        result = await search_modules("redis")
        assert "community.general.redis" in result
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_search_with_namespace(self, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_LIST)
        from ansible_know.server import search_modules
        result = await search_modules("package", namespace="ansible.builtin")
        assert "ansible.builtin.package" in result


class TestGetModuleDocTool:
    @pytest.mark.asyncio
    async def test_get_module_doc(self, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_DOC)
        from ansible_know.server import get_module_doc
        result = await get_module_doc("ansible.builtin.package")
        assert result["module_name"] == "ansible.builtin.package"
        assert result["short_description"] == "Generic OS package manager"
        assert len(result["params"]) == 3
        assert result["is_api_module"] is False


def _extract_call_tool_data(result):
    """Extract deserialized dict data from a FastMCP CallToolResult.

    ``.data`` can be a non-subscriptable ``Root`` object for TypedDict tool
    returns, so JSON-parse ``.content`` instead (mirrors
    ``tests/integration/test_mcp_e2e.py::_extract_data``).
    """
    if hasattr(result, "content"):
        for item in result.content:
            if hasattr(item, "text"):
                try:
                    return json.loads(item.text)
                except (json.JSONDecodeError, TypeError):
                    continue
    if hasattr(result, "data") and result.data is not None:
        return result.data
    return result


class TestFastMCP4Migration:
    """FastMCP 4 / MCP 2026-07-28 migration: protocol floor + handle roundtrip smoke."""

    @pytest.mark.asyncio
    async def test_protocol_revision_is_2026_07_28(self):
        # N2: don't hard-code the exact revision string brittly — assert we
        # left the old SDK behind and are on mcp 2.x / the new revision.
        from importlib.metadata import version

        import mcp.types as t

        assert t.LATEST_PROTOCOL_VERSION != "2025-11-25"
        assert int(version("mcp").split(".")[0]) >= 2

    @pytest.mark.asyncio
    async def test_inmemory_handle_roundtrip_smoke_under_fastmcp4(self, mock_ansible_doc):
        # In-memory Client exercises the proven-local (default-handle) branch only.
        from fastmcp import Client

        from ansible_know.server import mcp
        from ansible_know.state import DEFAULT_HANDLE

        ufw_doc = {
            "community.general.ufw": {
                "doc": {
                    "module": "community.general.ufw",
                    "short_description": "Manage firewall with UFW",
                    "description": ["Manage firewall with UFW."],
                    "options": {},
                },
                "examples": "",
            }
        }
        mock_ansible_doc.return_value = json.dumps(ufw_doc)

        with patch(
            "ansible_know.collections.CollectionManager.ensure_collection",
            return_value={
                "namespace": "community.general",
                "version": "9.0.0",
                "status": "installed",
                "message": "Installed community.general v9.0.0 (latest).",
            },
        ):
            async with Client(mcp) as client:
                ensure_res = await client.call_tool(
                    "ensure_collection", {"collection_namespace": "community.general"}
                )
                ensure_data = _extract_call_tool_data(ensure_res)
                handle = ensure_data["handle"]
                assert handle == DEFAULT_HANDLE

                out = await client.call_tool(
                    "get_module_doc",
                    {"module_name": "community.general.ufw", "collection_handle": handle},
                )
                out_data = _extract_call_tool_data(out)
        assert "error" not in out_data


class TestLifespanShutdown:
    """Deterministic session cleanup at lifespan shutdown (#269)."""

    @pytest.mark.asyncio
    async def test_lifespan_teardown_calls_close_all(self, monkeypatch):
        from unittest.mock import AsyncMock

        from fastmcp import Client

        from ansible_know.server import mcp
        from ansible_know.state import SessionManager

        close_all_mock = AsyncMock(return_value=0)
        monkeypatch.setattr(SessionManager, "close_all", close_all_mock)

        async with Client(mcp):
            pass

        close_all_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_lifespan_teardown_removes_session_temp_dirs(self):
        """A session's temp dir must not survive the server (#269)."""
        import os

        from fastmcp import Client

        from ansible_know import server as server_module
        from ansible_know.server import mcp
        from ansible_know.state import DEFAULT_HANDLE

        async with Client(mcp):
            manager = server_module._session_manager
            assert manager is not None
            state = await manager.get_or_create(DEFAULT_HANDLE)
            tmp_path = state.collection_manager._get_or_create_tmpdir()
            assert os.path.isdir(tmp_path)

        manager = server_module._session_manager
        assert manager is not None
        assert manager.session_count == 0
        assert not os.path.isdir(tmp_path)

    @pytest.mark.asyncio
    async def test_lifespan_teardown_propagates_close_all_failure(
        self, monkeypatch
    ):
        """Teardown hardening (#269 review): close_all's per-session
        isolation covers Exceptions, but a BaseException (e.g. cancellation)
        can still propagate from the drain — lifespan teardown must not
        swallow it. (#301 removed the former nested-client close that the
        finally used to guarantee.)"""
        from unittest.mock import AsyncMock

        from fastmcp import Client

        from ansible_know.server import mcp
        from ansible_know.state import SessionManager

        close_all_mock = AsyncMock(side_effect=RuntimeError("drain boom"))
        monkeypatch.setattr(SessionManager, "close_all", close_all_mock)

        with pytest.raises(RuntimeError, match="drain boom"):
            async with Client(mcp):
                pass

        close_all_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_lifespan_teardown_is_safe_with_no_sessions(self):
        from fastmcp import Client

        from ansible_know import server as server_module
        from ansible_know.server import mcp

        async with Client(mcp):
            pass

        manager = server_module._session_manager
        assert manager is not None
        assert manager.session_count == 0


class TestSearchDocsTool:
    @pytest.mark.asyncio
    async def test_search_docs(self, mock_doc_fetch):
        from ansible_know.server import search_docs
        results = await search_docs("playbook")
        assert len(results) == 1
        assert results[0]["title"] == "Playbook Guide"


class TestGetCollectionManifestTool:
    @pytest.mark.asyncio
    async def test_returns_error_for_empty_collection(self, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps({})
        from ansible_know.server import get_collection_manifest
        result = await get_collection_manifest("nonexistent.collection")
        assert "error" in result


class TestListSkillsTool:
    @pytest.mark.asyncio
    async def test_returns_empty_when_no_skills(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        from ansible_know.server import list_skills
        result = await list_skills()
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_top_level_skills(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        skill_dir = tmp_path / "netbox.netbox"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("---\nname: netbox.netbox\ndescription: Collection guide\n---\n")
        from ansible_know.server import list_skills
        result = await list_skills()
        assert len(result) == 1
        assert result[0]["name"] == "netbox.netbox"
        assert result[0]["description"] == "Collection guide"

    @pytest.mark.asyncio
    async def test_returns_collection_skills_with_filter(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        mod_dir = tmp_path / "netbox-netbox" / "netbox-device"
        mod_dir.mkdir(parents=True)
        (mod_dir / "SKILL.md").write_text("---\nname: netbox.netbox.netbox_device\ndescription: Device\n---\n")
        from ansible_know.server import list_skills
        result = await list_skills(collection="netbox.netbox")
        assert len(result) == 1
        assert result[0]["name"] == "netbox.netbox.netbox_device"
        assert result[0]["description"] == "Device"

    @pytest.mark.asyncio
    async def test_returns_empty_for_nonexistent_collection(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        from ansible_know.server import list_skills
        result = await list_skills(collection="nonexistent.collection")
        assert result == []

    @pytest.mark.asyncio
    async def test_rejects_invalid_collection_name(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        from ansible_know.server import list_skills
        result = await list_skills(collection="bad!")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_merges_skills_path_dirs(self, tmp_path, monkeypatch):
        project = tmp_path / "project"
        bundled = tmp_path / "bundled"
        for root, name, desc in (
            (project, "netbox.netbox", "project"),
            (bundled, "netbox.netbox", "bundled"),
            (bundled, "ansible.builtin", "builtin"),
        ):
            d = root / name
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: {desc}\n---\n"
            )
        monkeypatch.setenv(
            "ANSIBLE_KNOW_SKILLS_PATH",
            f"{project}:{bundled}",
        )
        from ansible_know.server import list_skills
        result = await list_skills()
        assert isinstance(result, list)
        by_name = {e["name"]: e["description"] for e in result}
        assert by_name["netbox.netbox"] == "project"
        assert by_name["ansible.builtin"] == "builtin"

    @pytest.mark.asyncio
    async def test_merges_skills_path_with_collection_filter(self, tmp_path, monkeypatch):
        project = tmp_path / "project"
        bundled = tmp_path / "bundled"
        for root, module, desc in (
            (project, "netbox-device", "project device"),
            (bundled, "netbox-device", "bundled device"),
            (bundled, "netbox-site", "bundled site"),
        ):
            d = root / "netbox-netbox" / module
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(
                f"---\nname: x\ndescription: {desc}\n---\n"
            )
        other = bundled / "ansible-builtin" / "copy"
        other.mkdir(parents=True)
        (other / "SKILL.md").write_text(
            "---\nname: x\ndescription: copy\n---\n"
        )
        monkeypatch.setenv(
            "ANSIBLE_KNOW_SKILLS_PATH",
            f"{project}:{bundled}",
        )
        from ansible_know.server import list_skills
        result = await list_skills(collection="netbox.netbox")
        assert isinstance(result, list)
        by_name = {e["name"]: e["description"] for e in result}
        assert by_name["netbox.netbox.netbox_device"] == "project device"
        assert by_name["netbox.netbox.netbox_site"] == "bundled site"
        assert "ansible.builtin.copy" not in by_name


class TestGetSkillTool:
    @pytest.mark.asyncio
    async def test_returns_not_found(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        from ansible_know.server import get_skill
        result = await get_skill("ansible.builtin.nonexistent")
        assert "error" in result
        assert "not found" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_reads_nested_skill(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        nested = tmp_path / "netbox-netbox" / "netbox-device"
        nested.mkdir(parents=True)
        (nested / "SKILL.md").write_text("nested skill content")
        from ansible_know.server import get_skill
        result = await get_skill("netbox.netbox.netbox_device")
        assert result == "nested skill content"

    @pytest.mark.asyncio
    async def test_reads_collection_skill_by_namespace(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        coll_dir = tmp_path / "netbox.netbox"
        coll_dir.mkdir(parents=True)
        (coll_dir / "SKILL.md").write_text("collection skill content")
        from ansible_know.server import get_skill
        result = await get_skill("netbox.netbox")
        assert result == "collection skill content"

    @pytest.mark.asyncio
    async def test_falls_back_to_flat_layout(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        flat = tmp_path / "ansible.builtin.copy"
        flat.mkdir(parents=True)
        (flat / "SKILL.md").write_text("flat skill content")
        from ansible_know.server import get_skill
        result = await get_skill("ansible.builtin.copy")
        assert result == "flat skill content"

    @pytest.mark.asyncio
    async def test_skills_path_first_match_wins(self, tmp_path, monkeypatch):
        project = tmp_path / "project"
        bundled = tmp_path / "bundled"
        for root, content in ((project, "from project"), (bundled, "from bundled")):
            d = root / "netbox.netbox"
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(content)
        monkeypatch.setenv(
            "ANSIBLE_KNOW_SKILLS_PATH",
            f"{project}:{bundled}",
        )
        from ansible_know.server import get_skill
        result = await get_skill("netbox.netbox")
        assert result == "from project"

    @pytest.mark.asyncio
    async def test_skills_path_nested_first_match_wins(self, tmp_path, monkeypatch):
        project = tmp_path / "project"
        bundled = tmp_path / "bundled"
        for root, content in (
            (project, "from project nested"),
            (bundled, "from bundled nested"),
        ):
            d = root / "netbox-netbox" / "netbox-device"
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(content)
        only = bundled / "netbox-netbox" / "netbox-site"
        only.mkdir(parents=True)
        (only / "SKILL.md").write_text("bundled only nested")
        monkeypatch.setenv(
            "ANSIBLE_KNOW_SKILLS_PATH",
            f"{project}:{bundled}",
        )
        from ansible_know.server import get_skill
        assert await get_skill("netbox.netbox.netbox_device") == "from project nested"
        assert await get_skill("netbox.netbox.netbox_site") == "bundled only nested"


class TestGenerateSkillTool:
    @pytest.mark.asyncio
    async def test_generates_skill(self, tmp_path, mock_ansible_doc, monkeypatch):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_DOC)
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        from ansible_know.server import generate_skill
        result = await generate_skill("ansible.builtin.package")
        assert "ansible.builtin.package" in result
        assert (tmp_path / "ansible-builtin" / "package" / "SKILL.md").exists()


class TestGenerateCollectionSkillsTool:
    @pytest.mark.asyncio
    async def test_generates_collection_skills(self, tmp_path, mock_ansible_doc, monkeypatch):
        # Module list, role list (empty), 14x plugin list (empty), then 1 batch module docs
        responses = [
            json.dumps(SAMPLE_MODULE_LIST),  # search_modules
            json.dumps({}),  # list_roles
        ]
        # 14 plugin types all return empty
        responses.extend([json.dumps({})] * 14)
        # 1 batched module doc fetch (was 4 per-module calls)
        responses.append(json.dumps(sample_batch_module_docs()))

        mock_ansible_doc.side_effect = responses
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        from ansible_know.server import generate_collection_skills
        result = await generate_collection_skills("ansible.builtin", install_to=str(tmp_path))
        assert result["total"] == 4
        assert result["succeeded"] + result["failed"] == 4
        assert result["collection_skill"] == "ansible.builtin"
        assert (tmp_path / "ansible-builtin" / "SKILL.md").exists()

    @pytest.mark.asyncio
    async def test_batches_module_doc_fetches(self, tmp_path, mock_ansible_doc, monkeypatch):
        """N modules must not trigger N ansible-doc subprocesses for docs."""
        responses = [
            json.dumps(SAMPLE_MODULE_LIST),
            json.dumps({}),
        ]
        responses.extend([json.dumps({})] * 14)
        responses.append(json.dumps(sample_batch_module_docs()))
        mock_ansible_doc.side_effect = responses
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)

        from ansible_know.server import generate_collection_skills
        result = await generate_collection_skills("ansible.builtin", install_to=str(tmp_path))

        assert result["succeeded"] == 4
        doc_calls = [
            c for c in mock_ansible_doc.call_args_list
            if "--list" not in c.args and "-t" not in c.args
        ]
        assert len(doc_calls) == 1
        # All four FQCNs in a single ansible-doc argv
        assert set(SAMPLE_MODULE_LIST).issubset(set(doc_calls[0].args))

    @pytest.mark.asyncio
    async def test_galaxy_batch_fallback(self, tmp_path, mock_ansible_doc, monkeypatch):
        """When search_modules returns empty, falls back to Galaxy batch fetch."""
        # search_modules returns empty (collection not installed)
        # list_roles returns empty
        # 14 plugin types return empty
        responses = [
            json.dumps({}),  # search_modules — empty
            json.dumps({}),  # list_roles — empty
        ]
        responses.extend([json.dumps({})] * 14)  # 14 plugin types

        mock_ansible_doc.side_effect = responses
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)

        sample_batch = {
            "netbox.netbox.netbox_device": {
                "module_name": "netbox.netbox.netbox_device",
                "short_description": "Create, update or delete devices",
                "params": [{"name": "data", "type": "dict", "required": True,
                            "default": None, "choices": None,
                            "description": "Device data", "aliases": []}],
                "examples": "- name: Create\n  netbox.netbox.netbox_device:\n    data: {}\n",
                "is_api_module": True,
            },
        }

        with patch(
            "ansible_know.resolution.resolve_collection_module_docs",
            new_callable=AsyncMock,
            return_value={
                "modules": sample_batch,
                "doc_source": "galaxy",
                "doc_version": "3.23.0",
            },
        ):
            from ansible_know.server import generate_collection_skills
            result = await generate_collection_skills(
                "netbox.netbox", install_to=str(tmp_path),
            )

        assert result["total"] == 1
        assert result["succeeded"] == 1
        assert (tmp_path / "netbox-netbox" / "netbox-device" / "SKILL.md").exists()

    @pytest.mark.asyncio
    async def test_updates_agents_md(self, tmp_path, mock_ansible_doc, monkeypatch):
        """generate_collection_skills calls update_agents_md after writing skills."""
        responses = [
            json.dumps(SAMPLE_MODULE_LIST),
            json.dumps({}),
        ]
        responses.extend([json.dumps({})] * 14)
        responses.append(json.dumps(sample_batch_module_docs()))

        mock_ansible_doc.side_effect = responses
        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", skills_dir)

        mock_update = MagicMock()
        with patch("ansible_know.skills.update_agents_md", mock_update), \
             patch("ansible_know.config.get_project_root", return_value=tmp_path):
            from ansible_know.server import generate_collection_skills
            result = await generate_collection_skills(
                "ansible.builtin", install_to=str(skills_dir),
            )

        assert result["succeeded"] + result["failed"] == result["total"]
        mock_update.assert_called_once_with(tmp_path, skills_dir)

    @pytest.mark.asyncio
    async def test_agents_md_validation_error_does_not_mask_success(
        self, tmp_path, mock_ansible_doc, monkeypatch,
    ):
        """ValidationError from update_agents_md must not turn success into error."""
        from ansible_know.errors import ValidationError

        responses = [
            json.dumps(SAMPLE_MODULE_LIST),
            json.dumps({}),
        ]
        responses.extend([json.dumps({})] * 14)
        responses.append(json.dumps(sample_batch_module_docs()))
        mock_ansible_doc.side_effect = responses

        skills_dir = tmp_path / "skills"
        skills_dir.mkdir()
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", skills_dir)

        mock_update = MagicMock(side_effect=ValidationError("Install path not allowed"))
        with patch("ansible_know.skills.update_agents_md", mock_update), \
             patch("ansible_know.config.get_project_root", return_value=tmp_path):
            from ansible_know.server import generate_collection_skills
            result = await generate_collection_skills(
                "ansible.builtin", install_to=str(skills_dir),
            )

        assert "error" not in result
        assert result["succeeded"] + result["failed"] == result["total"]

    @pytest.mark.asyncio
    async def test_skips_agents_md_when_install_to_diverges(
        self, tmp_path, mock_ansible_doc, monkeypatch,
    ):
        """Do not update AGENTS.md when skills land outside project skills/."""
        responses = [
            json.dumps(SAMPLE_MODULE_LIST),
            json.dumps({}),
        ]
        responses.extend([json.dumps({})] * 14)
        responses.append(json.dumps(sample_batch_module_docs()))
        mock_ansible_doc.side_effect = responses

        other_dir = tmp_path / "elsewhere"
        other_dir.mkdir()
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path / "skills")

        mock_update = MagicMock()
        with patch("ansible_know.skills.update_agents_md", mock_update), \
             patch("ansible_know.config.get_project_root", return_value=tmp_path):
            from ansible_know.server import generate_collection_skills
            result = await generate_collection_skills(
                "ansible.builtin", install_to=str(other_dir),
            )

        assert "error" not in result
        mock_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_batches_plugin_doc_fetches(self, tmp_path, mock_ansible_doc, monkeypatch):
        """Plugins of one type share a single ansible-doc -t <type> call."""
        lookup_plugins = {
            "ansible.builtin.env": SAMPLE_PLUGIN_LIST["ansible.builtin.env"],
            "ansible.builtin.file": SAMPLE_PLUGIN_LIST["ansible.builtin.file"],
        }
        batch_plugin_docs = dict.fromkeys(
            lookup_plugins, SAMPLE_PLUGIN_DOC["netbox.netbox.nb_lookup"],
        )

        def side_effect(*args, **kwargs):
            if "--list" in args and "-t" in args:
                # Only the lookup type has plugins; others empty.
                idx = args.index("-t")
                if args[idx + 1] == "lookup":
                    return json.dumps(lookup_plugins)
                return json.dumps({})
            if "--list" in args:
                return json.dumps({})  # no modules
            if "-t" in args and "lookup" in args:
                return json.dumps(batch_plugin_docs)
            return json.dumps({})

        mock_ansible_doc.side_effect = side_effect
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)

        with patch(
            "ansible_know.resolution.resolve_collection_module_docs",
            new_callable=AsyncMock,
            return_value={"error": "not installed"},
        ):
            from ansible_know.server import generate_collection_skills
            result = await generate_collection_skills(
                "ansible.builtin", install_to=str(tmp_path),
            )

        assert result["total"] == 2
        assert result["succeeded"] == 2
        plugin_doc_calls = [
            c for c in mock_ansible_doc.call_args_list
            if "--list" not in c.args and "-t" in c.args
        ]
        assert len(plugin_doc_calls) == 1
        assert set(lookup_plugins).issubset(set(plugin_doc_calls[0].args))


class TestFQCNValidation:
    @pytest.mark.asyncio
    async def test_rejects_path_traversal(self):
        from ansible_know.server import get_module_doc
        result = await get_module_doc("../../etc/passwd")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_rejects_shell_metacharacters(self):
        from ansible_know.server import get_module_doc
        result = await get_module_doc("; rm -rf /")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_rejects_empty_string(self):
        from ansible_know.server import get_module_doc
        result = await get_module_doc("")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_rejects_single_segment(self):
        from ansible_know.server import get_module_doc
        result = await get_module_doc("copy")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_rejects_two_segments(self):
        from ansible_know.server import get_module_doc
        result = await get_module_doc("ansible.builtin")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_accepts_valid_fqcn(self, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_DOC)
        from ansible_know.server import get_module_doc
        result = await get_module_doc("ansible.builtin.package")
        assert "error" not in result
        assert result["module_name"] == "ansible.builtin.package"

    @pytest.mark.asyncio
    async def test_rejects_dashes_in_fqcn(self):
        from ansible_know.server import get_module_doc
        result = await get_module_doc("my-namespace.my-collection.my-module")
        assert "error" in result


class TestNamespaceValidation:
    @pytest.mark.asyncio
    async def test_rejects_invalid_namespace(self):
        from ansible_know.server import get_collection_manifest
        result = await get_collection_manifest("../etc")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_rejects_three_segments(self):
        from ansible_know.server import get_collection_manifest
        result = await get_collection_manifest("a.b.c")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_accepts_valid_namespace(self, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps({})
        from ansible_know.server import get_collection_manifest
        result = await get_collection_manifest("ansible.builtin")
        assert "error" in result  # empty collection, but validation passed


class TestKeywordValidation:
    @pytest.mark.asyncio
    async def test_rejects_long_keyword(self):
        from ansible_know.server import search_modules
        result = await search_modules("a" * 201)
        assert "error" in result

    @pytest.mark.asyncio
    async def test_accepts_normal_keyword(self, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_LIST)
        from ansible_know.server import search_modules
        result = await search_modules("copy")
        assert "error" not in result


class TestQueryValidation:
    @pytest.mark.asyncio
    async def test_rejects_long_query(self):
        from ansible_know.server import search_docs
        result = await search_docs("a" * 501)
        assert "error" in result


class TestSkillNameValidation:
    @pytest.mark.asyncio
    async def test_get_skill_accepts_namespace(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        coll_dir = tmp_path / "netbox.netbox"
        coll_dir.mkdir()
        (coll_dir / "SKILL.md").write_text("collection skill")
        from ansible_know.server import get_skill
        result = await get_skill("netbox.netbox")
        assert result == "collection skill"

    @pytest.mark.asyncio
    async def test_get_skill_rejects_single_segment(self):
        from ansible_know.server import get_skill
        result = await get_skill("copy")
        assert "error" in result


class TestSkillToolsExecutorAffinity:
    """Async tools are not FastMCP-threadpooled; path resolve must stay in executor."""

    @pytest.mark.asyncio
    async def test_list_skills_resolves_dirs_via_executor(self, tmp_path, monkeypatch):
        """get_skills_dirs() must not run on the event loop (async tools skip FastMCP offload)."""
        import threading

        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        import ansible_know.config as config
        import ansible_know.server as srv

        main_thread = threading.current_thread()
        real_get_dirs = config.get_skills_dirs

        def tracking_get_dirs():
            assert threading.current_thread() is not main_thread, (
                "get_skills_dirs ran on the event-loop thread"
            )
            return real_get_dirs()

        with (
            patch(
                "ansible_know.server.run_in_executor",
                wraps=srv.run_in_executor,
            ) as mock_rie,
            patch("ansible_know.config.get_skills_dirs", side_effect=tracking_get_dirs),
        ):
            result = await srv.list_skills()

        mock_rie.assert_called_once()
        assert mock_rie.call_args.args[0].__name__ == "_list_skills"
        assert result == []

    @pytest.mark.asyncio
    async def test_get_skill_resolves_dirs_via_executor(self, tmp_path, monkeypatch):
        """get_skills_dirs() must not run on the event loop (async tools skip FastMCP offload)."""
        import threading

        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        import ansible_know.config as config
        import ansible_know.server as srv

        main_thread = threading.current_thread()
        real_get_dirs = config.get_skills_dirs

        def tracking_get_dirs():
            assert threading.current_thread() is not main_thread, (
                "get_skills_dirs ran on the event-loop thread"
            )
            return real_get_dirs()

        with (
            patch(
                "ansible_know.server.run_in_executor",
                wraps=srv.run_in_executor,
            ) as mock_rie,
            patch("ansible_know.config.get_skills_dirs", side_effect=tracking_get_dirs),
        ):
            result = await srv.get_skill("ansible.builtin.copy")

        mock_rie.assert_called_once()
        assert mock_rie.call_args.args[0].__name__ == "_read_skill"
        assert "error" in result


class TestGetSkillSync:
    def test_returns_content_for_namespace_skill(self, tmp_path):
        from ansible_know.skills import get_skill_sync

        coll_dir = tmp_path / "netbox.netbox"
        coll_dir.mkdir()
        (coll_dir / "SKILL.md").write_text("collection skill content")
        assert get_skill_sync(tmp_path, "netbox.netbox") == "collection skill content"

    def test_returns_content_for_nested_module_skill(self, tmp_path):
        from ansible_know.skills import get_skill_sync

        mod_dir = tmp_path / "netbox-netbox" / "netbox-device"
        mod_dir.mkdir(parents=True)
        (mod_dir / "SKILL.md").write_text("module skill content")
        assert get_skill_sync(tmp_path, "netbox.netbox.netbox_device") == "module skill content"

    def test_falls_back_to_flat_layout(self, tmp_path):
        from ansible_know.skills import get_skill_sync

        flat_dir = tmp_path / "netbox.netbox.netbox_device"
        flat_dir.mkdir()
        (flat_dir / "SKILL.md").write_text("flat skill content")
        assert get_skill_sync(tmp_path, "netbox.netbox.netbox_device") == "flat skill content"

    def test_raises_for_missing_skill(self, tmp_path):
        from ansible_know.skills import get_skill_sync

        with pytest.raises(FileNotFoundError, match="not found"):
            get_skill_sync(tmp_path, "no.such.module")


class TestExtractSkillDescription:
    def test_extracts_simple_description(self, tmp_path):
        from ansible_know.skills import extract_skill_description

        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text("---\nname: test\ndescription: A test skill\n---\n")
        assert extract_skill_description(skill_md) == "A test skill"

    def test_returns_empty_when_no_description(self, tmp_path):
        from ansible_know.skills import extract_skill_description

        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text("---\nname: test\n---\nSome content\n")
        assert extract_skill_description(skill_md) == ""

    def test_returns_empty_for_empty_file(self, tmp_path):
        from ansible_know.skills import extract_skill_description

        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text("")
        assert extract_skill_description(skill_md) == ""

    def test_strips_folded_scalar_marker(self, tmp_path):
        from ansible_know.skills import extract_skill_description

        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text("---\nname: test\ndescription: >-\n  Multiline\n---\n")
        assert extract_skill_description(skill_md) == ""

    def test_description_with_colon_in_value(self, tmp_path):
        from ansible_know.skills import extract_skill_description

        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text("---\nname: test\ndescription: Manage devices: create and update\n---\n")
        assert extract_skill_description(skill_md) == "Manage devices: create and update"

    def test_description_bare_colon_no_value(self, tmp_path):
        from ansible_know.skills import extract_skill_description

        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text("---\nname: test\ndescription:\n---\n")
        assert extract_skill_description(skill_md) == ""


class TestPathTraversal:
    @pytest.mark.asyncio
    async def test_get_skill_blocks_traversal(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        from ansible_know.server import get_skill
        result = await get_skill("../../etc/passwd")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_generate_skill_blocks_etc(self):
        from ansible_know.server import generate_skill
        result = await generate_skill("ansible.builtin.copy", install_to="/etc/evil")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_generate_skill_blocks_usr(self):
        from ansible_know.server import generate_skill
        result = await generate_skill("ansible.builtin.copy", install_to="/usr/local/evil")
        assert "error" in result


class TestErrorSanitization:
    @pytest.mark.asyncio
    async def test_error_strips_paths(self):
        from ansible_know.validation import sanitize_error
        msg = "Failed at /home/user/.ansible/tmp/something: permission denied"
        sanitized = sanitize_error(msg)
        assert "/home/user" not in sanitized
        assert "<path>" in sanitized

    @pytest.mark.asyncio
    async def test_error_preserves_message(self):
        from ansible_know.validation import sanitize_error
        msg = "Module not found"
        assert sanitize_error(msg) == msg


class TestOutputTruncation:
    @pytest.mark.asyncio
    async def test_truncates_large_response(self):
        from ansible_know.validation import MAX_RESPONSE_SIZE, truncate_response
        large = "x" * (MAX_RESPONSE_SIZE + 100)
        result = truncate_response(large)
        assert len(result) < len(large)
        assert "Truncated" in result

    @pytest.mark.asyncio
    async def test_preserves_small_response(self):
        from ansible_know.validation import truncate_response
        small = "hello world"
        assert truncate_response(small) == small


class TestEnsureCollectionTool:
    @pytest.mark.asyncio
    async def test_installs_collection(self):
        galaxy_stdout = "Installing 'netbox.netbox:4.1.0' to '<path>'\nnetbox.netbox:4.1.0 was installed successfully"
        mock_result = MagicMock()
        mock_result.stdout = galaxy_stdout
        mock_result.stderr = ""
        mock_result.returncode = 0
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=mock_result):
                from ansible_know.server import ensure_collection
                result = await ensure_collection("netbox.netbox")
        assert result["status"] == "installed"
        assert result["namespace"] == "netbox.netbox"

    @pytest.mark.asyncio
    async def test_invalid_namespace(self):
        from ansible_know.server import ensure_collection
        result = await ensure_collection("../etc")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_invalid_version(self):
        from ansible_know.server import ensure_collection
        result = await ensure_collection("netbox.netbox", version="; rm -rf /")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_valid_version_format(self):
        galaxy_stdout = "Installing 'netbox.netbox:3.9.0' to '<path>'\nnetbox.netbox:3.9.0 was installed successfully"
        mock_result = MagicMock()
        mock_result.stdout = galaxy_stdout
        mock_result.stderr = ""
        mock_result.returncode = 0
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=mock_result):
                from ansible_know.server import ensure_collection
                result = await ensure_collection("netbox.netbox", version="3.9.0")
        assert result["status"] == "installed"
        assert result["version"] == "3.9.0"


class TestCollectionHandleThreading:
    """Task 3: collection_handle threading through stateful tools; ensure_collection mints/returns it."""

    @staticmethod
    def _remote_ctx(shared=None):
        from ansible_know.collections import CollectionManager
        from ansible_know.state import SessionManager, SharedState

        shared = shared if shared is not None else SharedState()
        sessions = SessionManager(shared, collection_factory=CollectionManager)
        ctx = _make_mock_ctx(None, shared)
        ctx.lifespan_context["sessions"] = sessions
        return ctx

    @staticmethod
    def _local_ctx():
        from ansible_know.collections import CollectionManager
        from ansible_know.state import SessionManager, SharedState

        shared = SharedState()
        sessions = SessionManager(shared, collection_factory=CollectionManager)
        ctx = _make_mock_ctx(None, shared)
        ctx.lifespan_context["sessions"] = sessions
        return ctx

    @staticmethod
    def _mock_galaxy_install_result():
        galaxy_stdout = (
            "Installing 'netbox.netbox:4.1.0' to '<path>'\n"
            "netbox.netbox:4.1.0 was installed successfully"
        )
        mock_result = MagicMock()
        mock_result.stdout = galaxy_stdout
        mock_result.stderr = ""
        mock_result.returncode = 0
        return mock_result

    @pytest.mark.asyncio
    async def test_ensure_collection_returns_default_handle_local(self, monkeypatch):
        from ansible_know.state import DEFAULT_HANDLE

        _patch_local(monkeypatch, True)
        ctx = self._local_ctx()
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=self._mock_galaxy_install_result()):
                from ansible_know.server import ensure_collection
                result = await ensure_collection("netbox.netbox", ctx=ctx)
        assert result["handle"] == DEFAULT_HANDLE

    @pytest.mark.asyncio
    async def test_ensure_collection_http_mints_handle(self, monkeypatch):
        from ansible_know.state import DEFAULT_HANDLE, is_valid_handle

        _patch_local(monkeypatch, False)
        ctx = self._remote_ctx()
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=self._mock_galaxy_install_result()):
                from ansible_know.server import ensure_collection
                result = await ensure_collection("netbox.netbox", ctx=ctx)
        assert result["handle"] != DEFAULT_HANDLE
        assert is_valid_handle(result["handle"])

    @pytest.mark.asyncio
    async def test_ensure_collection_http_does_not_crash_in_warn(self, monkeypatch):
        _patch_local(monkeypatch, False)
        ctx = self._remote_ctx()
        ctx.lifespan_context["shared"].version_info = {
            "installed": "0.1.0", "latest": "0.2.0", "outdated": True, "upgrade_command": "x",
        }
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=self._mock_galaxy_install_result()):
                from ansible_know.server import ensure_collection
                result = await ensure_collection("netbox.netbox", ctx=ctx)
        assert "handle" in result
        assert result["status"] in {"installed", "already_installed"}

    @pytest.mark.asyncio
    async def test_warning_tool_roundtrips_handle_on_http(self, monkeypatch, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_DOC)
        _patch_local(monkeypatch, False)
        ctx = self._remote_ctx()
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=self._mock_galaxy_install_result()):
                from ansible_know.server import ensure_collection
                handle = (await ensure_collection("netbox.netbox", ctx=ctx))["handle"]

        from ansible_know.server import get_module_doc
        out = await get_module_doc("netbox.netbox.netbox_device", collection_handle=handle, ctx=ctx)
        assert "error" not in out

    @pytest.mark.asyncio
    async def test_warning_tool_http_without_handle_errors(self, monkeypatch, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_DOC)
        _patch_local(monkeypatch, False)
        ctx = self._remote_ctx()

        from ansible_know.server import get_module_doc
        out = await get_module_doc("netbox.netbox.netbox_device", ctx=ctx)
        assert "error" in out
        assert "ensure_collection" in out["error"]

    @pytest.mark.asyncio
    async def test_consumer_tool_unknown_handle_errors(self, monkeypatch, mock_ansible_doc):
        from ansible_know.state import mint_handle

        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_DOC)
        _patch_local(monkeypatch, False)
        ctx = self._remote_ctx()

        from ansible_know.server import get_module_doc
        out = await get_module_doc(
            "netbox.netbox.netbox_device", collection_handle=mint_handle(), ctx=ctx,
        )
        assert "error" in out
        assert "ensure_collection" in out["error"]


class TestMissingCollectionHints:
    @pytest.mark.asyncio
    async def test_get_module_doc_hint_suppressed_on_double_failure(self, mock_ansible_doc):
        from ansible_know.errors import CollectionNotFoundError, GalaxyError
        mock_ansible_doc.side_effect = CollectionNotFoundError(
            "ansible-doc failed (exit 1): netbox.netbox.netbox_device has no attribute"
        )
        with patch(
            "ansible_know.galaxy.GalaxyClient.fetch_module_doc",
            side_effect=GalaxyError("not found on Galaxy"),
        ):
            from ansible_know.server import get_module_doc
            result = await get_module_doc("netbox.netbox.netbox_device")
        assert "error" in result
        assert "ensure_collection" not in result["error"]

    @pytest.mark.asyncio
    async def test_get_module_doc_hint_suppressed_when_galaxy_tried(self, mock_ansible_doc):
        from ansible_know.errors import CollectionNotFoundError, GalaxyError
        mock_ansible_doc.side_effect = CollectionNotFoundError(
            "ansible-doc failed (exit 1): netbox.netbox was not found"
        )
        with patch(
            "ansible_know.galaxy.GalaxyClient.fetch_module_doc",
            side_effect=GalaxyError("Galaxy also failed"),
        ):
            from ansible_know.server import get_module_doc
            result = await get_module_doc("netbox.netbox.netbox_device")
        assert "error" in result
        assert "ensure_collection" not in result["error"]

    @pytest.mark.asyncio
    async def test_search_modules_hint(self, mock_ansible_doc):
        from ansible_know.errors import CollectionNotFoundError
        mock_ansible_doc.side_effect = CollectionNotFoundError(
            "ansible-doc failed (exit 1): netbox.netbox was not found"
        )
        from ansible_know.server import search_modules
        result = await search_modules("device", namespace="netbox.netbox")
        assert "ensure_collection" in result["error"]

    @pytest.mark.asyncio
    async def test_generate_skill_hint_suppressed_on_double_failure(self, mock_ansible_doc):
        from ansible_know.errors import CollectionNotFoundError, GalaxyError
        mock_ansible_doc.side_effect = CollectionNotFoundError(
            "ansible-doc failed (exit 1): netbox.netbox.netbox_device could not be found"
        )
        with patch(
            "ansible_know.galaxy.GalaxyClient.fetch_module_doc",
            side_effect=GalaxyError("not found on Galaxy"),
        ):
            from ansible_know.server import generate_skill
            result = await generate_skill("netbox.netbox.netbox_device")
        assert "error" in result
        assert "ensure_collection" not in result["error"]

    @pytest.mark.asyncio
    async def test_no_hint_for_unrelated_errors(self, mock_ansible_doc, monkeypatch):
        from ansible_know.errors import AnsibleDocError, GalaxyError

        # The Galaxy fallback would otherwise make a real network call
        # to galaxy.ansible.com; the error path swallows connection
        # failures, so the leak was invisible without a socket guard
        # (#295). Patch at the same seam as the neighboring tests.
        monkeypatch.setattr(
            "ansible_know.galaxy.GalaxyClient.fetch_module_doc",
            AsyncMock(side_effect=GalaxyError("unreachable (test)")),
        )
        mock_ansible_doc.side_effect = AnsibleDocError("Some unrelated error")
        from ansible_know.server import get_module_doc
        result = await get_module_doc("ansible.builtin.copy")
        assert "ensure_collection" not in result.get("error", "")


class TestIsMissingCollectionError:
    def test_has_no_attribute(self):
        from ansible_know.errors import is_missing_collection_error
        assert is_missing_collection_error("netbox.netbox has no attribute") is True

    def test_was_not_found(self):
        from ansible_know.errors import is_missing_collection_error
        assert is_missing_collection_error("module was not found") is True

    def test_could_not_be_found(self):
        from ansible_know.errors import is_missing_collection_error
        assert is_missing_collection_error("could not be found in Galaxy") is True

    def test_unrelated_error(self):
        from ansible_know.errors import is_missing_collection_error
        assert is_missing_collection_error("ansible-doc timed out") is False

    def test_empty_string(self):
        from ansible_know.errors import is_missing_collection_error
        assert is_missing_collection_error("") is False

    def test_case_insensitive(self):
        from ansible_know.errors import is_missing_collection_error
        assert is_missing_collection_error("HAS NO ATTRIBUTE") is True


class TestGalaxyDocsFallback:
    @pytest.mark.asyncio
    async def test_get_module_doc_local_includes_doc_source(self, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_DOC)
        from ansible_know.server import get_module_doc
        result = await get_module_doc("ansible.builtin.package")
        assert result["doc_source"] == "local"

    @pytest.mark.asyncio
    async def test_get_module_doc_falls_back_to_galaxy(self, mock_ansible_doc):
        from ansible_know.errors import CollectionNotFoundError
        mock_ansible_doc.side_effect = CollectionNotFoundError(
            "ansible-doc failed (exit 1): netbox.netbox.netbox_device has no attribute"
        )

        galaxy_doc = {
            "netbox.netbox.netbox_device": {
                "doc": {
                    "short_description": "Create, update or delete devices",
                    "description": ["Manages devices."],
                    "options": {"data": {"type": "dict", "required": True}},
                    "author": [],
                    "notes": [],
                    "version_added": "0.1.0",
                },
                "examples": "",
                "return": [],
                "metadata": {},
            }
        }
        galaxy_meta = {"doc_source": "galaxy", "doc_version": "3.23.0"}

        with patch(
            "ansible_know.galaxy.GalaxyClient.fetch_module_doc",
            return_value=(galaxy_doc, galaxy_meta),
        ):
            from ansible_know.server import get_module_doc
            result = await get_module_doc("netbox.netbox.netbox_device")

        assert result["module_name"] == "netbox.netbox.netbox_device"
        assert result["doc_source"] == "galaxy"
        assert result["doc_version"] == "3.23.0"
        assert result["short_description"] == "Create, update or delete devices"

    @pytest.mark.asyncio
    async def test_get_module_doc_falls_back_to_galaxy_on_ansible_doc_error(self, mock_ansible_doc):
        from ansible_know.errors import AnsibleDocError, GalaxyError
        mock_ansible_doc.side_effect = AnsibleDocError("ansible-doc timed out")

        with patch(
            "ansible_know.galaxy.GalaxyClient.fetch_module_doc",
            side_effect=GalaxyError("not found on Galaxy"),
        ):
            from ansible_know.server import get_module_doc
            result = await get_module_doc("ansible.builtin.copy")
        assert "error" in result
        assert "not found on Galaxy" in result["error"]

    @pytest.mark.asyncio
    async def test_get_module_doc_returns_error_when_both_fail(self, mock_ansible_doc):
        from ansible_know.errors import CollectionNotFoundError, GalaxyError
        mock_ansible_doc.side_effect = CollectionNotFoundError(
            "ansible-doc failed (exit 1): some.col.mod was not found"
        )

        with patch(
            "ansible_know.galaxy.GalaxyClient.fetch_module_doc",
            side_effect=GalaxyError("Module 'mod' not found in some.col docs-blob."),
        ):
            from ansible_know.server import get_module_doc
            result = await get_module_doc("some.col.mod")

        assert "error" in result

    @pytest.mark.asyncio
    async def test_generate_skill_falls_back_to_galaxy(self, mock_ansible_doc, tmp_path, monkeypatch):
        from ansible_know.errors import CollectionNotFoundError
        mock_ansible_doc.side_effect = CollectionNotFoundError(
            "ansible-doc failed (exit 1): netbox.netbox.netbox_device has no attribute"
        )

        galaxy_doc = {
            "netbox.netbox.netbox_device": {
                "doc": {
                    "short_description": "Create, update or delete devices",
                    "description": ["Manages devices."],
                    "options": {"data": {"type": "dict", "required": True}},
                    "author": [],
                    "notes": [],
                    "version_added": "0.1.0",
                },
                "examples": "- name: Create device\n  netbox.netbox.netbox_device:\n    data:\n      name: Test\n",
                "return": [],
                "metadata": {},
            }
        }
        galaxy_meta = {"doc_source": "galaxy", "doc_version": "3.23.0"}

        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        with patch(
            "ansible_know.galaxy.GalaxyClient.fetch_module_doc",
            return_value=(galaxy_doc, galaxy_meta),
        ):
            from ansible_know.server import generate_skill
            result = await generate_skill("netbox.netbox.netbox_device")

        assert "netbox.netbox.netbox_device" in result
        assert (tmp_path / "netbox-netbox" / "netbox-device" / "SKILL.md").exists()


class TestResourceFunctions:
    @pytest.mark.asyncio
    async def test_resource_skills_list_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        from ansible_know.server import resource_skills_list
        result = json.loads(await resource_skills_list())
        assert result == []

    @pytest.mark.asyncio
    async def test_resource_skills_list_with_skills(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        skill_dir = tmp_path / "ansible.builtin"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("# Codex skill")
        from ansible_know.server import resource_skills_list
        result = json.loads(await resource_skills_list())
        assert "ansible.builtin" in result

    @pytest.mark.asyncio
    async def test_resource_skills_list_resolves_dirs_via_executor(self, tmp_path, monkeypatch):
        """get_skills_dirs() must not run on the event loop (async drops FastMCP offload)."""
        import threading

        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        import ansible_know.config as config
        import ansible_know.server as srv

        main_thread = threading.current_thread()
        real_get_dirs = config.get_skills_dirs

        def tracking_get_dirs():
            assert threading.current_thread() is not main_thread, (
                "get_skills_dirs ran on the event-loop thread"
            )
            return real_get_dirs()

        with (
            patch(
                "ansible_know.server.run_in_executor",
                wraps=srv.run_in_executor,
            ) as mock_rie,
            patch("ansible_know.config.get_skills_dirs", side_effect=tracking_get_dirs),
        ):
            result = json.loads(await srv.resource_skills_list())

        mock_rie.assert_called_once()
        assert mock_rie.call_args.args[0].__name__ == "_list_skill_names"
        assert result == []

    @pytest.mark.asyncio
    async def test_resource_skill_content_resolves_dirs_via_executor(self, tmp_path, monkeypatch):
        """get_skills_dirs() must not run on the event loop (async drops FastMCP offload)."""
        import threading

        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        import ansible_know.config as config
        import ansible_know.server as srv

        main_thread = threading.current_thread()
        real_get_dirs = config.get_skills_dirs

        def tracking_get_dirs():
            assert threading.current_thread() is not main_thread, (
                "get_skills_dirs ran on the event-loop thread"
            )
            return real_get_dirs()

        with (
            patch(
                "ansible_know.server.run_in_executor",
                wraps=srv.run_in_executor,
            ) as mock_rie,
            patch("ansible_know.config.get_skills_dirs", side_effect=tracking_get_dirs),
        ):
            result = await srv.resource_skill_content("ansible.builtin.copy")

        mock_rie.assert_called_once()
        assert mock_rie.call_args.args[0].__name__ == "_read_skill"
        assert "not found" in result.lower()

    @pytest.mark.asyncio
    async def test_resource_skill_content_not_found(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        from ansible_know.server import resource_skill_content
        result = await resource_skill_content("ansible.builtin.copy")
        assert "not found" in result.lower()

    @pytest.mark.asyncio
    async def test_resource_skill_content_reads_nested(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        nested = tmp_path / "ansible-builtin" / "copy"
        nested.mkdir(parents=True)
        (nested / "SKILL.md").write_text("nested content")
        from ansible_know.server import resource_skill_content
        result = await resource_skill_content("ansible.builtin.copy")
        assert result == "nested content"

    @pytest.mark.asyncio
    async def test_resource_skill_content_reads_collection_skill(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        coll_dir = tmp_path / "netbox.netbox"
        coll_dir.mkdir()
        (coll_dir / "SKILL.md").write_text("collection skill content")
        from ansible_know.server import resource_skill_content
        result = await resource_skill_content("netbox.netbox")
        assert result == "collection skill content"

    @pytest.mark.asyncio
    async def test_resource_skills_list_with_nested_skills(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        coll_dir = tmp_path / "netbox-netbox"
        coll_dir.mkdir()
        (coll_dir / "SKILL.md").write_text("# Collection skill")
        mod_dir = coll_dir / "netbox-device"
        mod_dir.mkdir()
        (mod_dir / "SKILL.md").write_text("# Device skill")
        from ansible_know.server import resource_skills_list
        result = json.loads(await resource_skills_list())
        assert "netbox.netbox" in result
        assert "netbox.netbox.netbox_device" in result

    @pytest.mark.asyncio
    async def test_resource_skills_list_merges_skills_path(self, tmp_path, monkeypatch):
        project = tmp_path / "project"
        bundled = tmp_path / "bundled"
        for root, name in (
            (project, "netbox.netbox"),
            (bundled, "netbox.netbox"),
            (bundled, "ansible.builtin"),
        ):
            d = root / name
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(f"# {name}")
        monkeypatch.setenv(
            "ANSIBLE_KNOW_SKILLS_PATH",
            f"{project}:{bundled}",
        )
        from ansible_know.server import resource_skills_list
        result = json.loads(await resource_skills_list())
        assert result.count("netbox.netbox") == 1
        assert "ansible.builtin" in result

    @pytest.mark.asyncio
    async def test_resource_skill_content_skills_path_first_wins(self, tmp_path, monkeypatch):
        project = tmp_path / "project"
        bundled = tmp_path / "bundled"
        for root, content in ((project, "from project"), (bundled, "from bundled")):
            d = root / "netbox-netbox" / "netbox-device"
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(content)
        monkeypatch.setenv(
            "ANSIBLE_KNOW_SKILLS_PATH",
            f"{project}:{bundled}",
        )
        from ansible_know.server import resource_skill_content
        assert await resource_skill_content("netbox.netbox.netbox_device") == "from project"

    @pytest.mark.asyncio
    async def test_resource_skill_content_flat_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        flat = tmp_path / "ansible.builtin.copy"
        flat.mkdir(parents=True)
        (flat / "SKILL.md").write_text("flat content")
        from ansible_know.server import resource_skill_content
        result = await resource_skill_content("ansible.builtin.copy")
        assert result == "flat content"

    @pytest.mark.asyncio
    async def test_resource_skill_content_invalid_fqcn(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        from ansible_know.server import resource_skill_content
        result = await resource_skill_content("../../etc/passwd")
        assert "invalid" in result.lower() or "expected" in result.lower()

    async def test_resource_installed_collections_empty(self):
        import ansible_know.server as srv
        from ansible_know.collections import CollectionManager
        from ansible_know.state import SessionManager, SharedState

        shared = SharedState()
        sessions = SessionManager(shared, collection_factory=CollectionManager)
        old = srv._session_manager
        try:
            srv._session_manager = sessions
            result = json.loads(await srv.resource_installed_collections())
        finally:
            srv._session_manager = old
        assert result == {}
        assert sessions.session_count == 0

    async def test_resource_installed_collections_with_data(self, monkeypatch):
        import ansible_know.server as srv
        from ansible_know.collections import CollectionManager
        from ansible_know.state import DEFAULT_HANDLE, SessionManager, SharedState

        sessions = SessionManager(SharedState(), collection_factory=CollectionManager)
        local = await sessions.get_or_create(DEFAULT_HANDLE)
        local.collection_manager._installed["netbox.netbox"] = "4.1.0"
        remote = await sessions.get_or_create("a" * 32)
        remote.collection_manager._installed["private.collection"] = "5.0.0"
        monkeypatch.setattr(srv, "_session_manager", sessions)
        _patch_local(monkeypatch, True)

        assert json.loads(await srv.resource_installed_collections()) == {"netbox.netbox": "4.1.0"}

    async def test_resource_installed_collections_remote_is_guarded(self, monkeypatch):
        import ansible_know.server as srv

        sessions = MagicMock()
        sessions.all_installed_collections = {"private.collection": "1.0"}
        sessions.get_existing = AsyncMock()
        monkeypatch.setattr(srv, "_session_manager", sessions)
        _patch_local(monkeypatch, False)

        assert json.loads(await srv.resource_installed_collections()) == {}
        sessions.get_existing.assert_not_awaited()

    async def test_resource_installed_collections_without_lifespan(self, monkeypatch):
        import ansible_know.server as srv

        monkeypatch.setattr(srv, "_session_manager", None)
        assert json.loads(await srv.resource_installed_collections()) == {}

    def test_resource_doc_sources(self):
        from ansible_know.server import resource_doc_sources
        result = json.loads(resource_doc_sources())
        assert isinstance(result, dict)
        assert len(result) >= 1

    @pytest.mark.asyncio
    async def test_resource_galaxy_servers_uses_shared_state(self):
        import ansible_know.server as srv
        from ansible_know.galaxy_config import GalaxyServerConfig
        from ansible_know.state import SharedState

        servers = [
            GalaxyServerConfig(name="ah", url="https://galaxy.example/api/", token="secret"),
            GalaxyServerConfig(name="public_galaxy", url="https://galaxy.ansible.com"),
        ]
        shared = SharedState(galaxy_servers=servers)
        old = srv._shared_state
        try:
            srv._shared_state = shared
            with (
                patch(
                    "ansible_know.server.run_in_executor",
                    wraps=srv.run_in_executor,
                ) as mock_rie,
                patch("ansible_know.galaxy_config.load_galaxy_servers") as mock_load,
            ):
                result = json.loads(await srv.resource_galaxy_servers())
            mock_load.assert_not_called()
            mock_rie.assert_not_called()
        finally:
            srv._shared_state = old

        assert result == [
            {
                "name": "ah",
                "url": "https://galaxy.example/api/",
                "auth": "token",
                "validate_certs": True,
            },
            {
                "name": "public_galaxy",
                "url": "https://galaxy.ansible.com",
                "auth": "none",
                "validate_certs": True,
            },
        ]
        assert "secret" not in json.dumps(result)

    @pytest.mark.asyncio
    async def test_resource_galaxy_servers_loads_via_executor_when_unshared(self):
        import ansible_know.server as srv
        from ansible_know.galaxy_config import GalaxyServerConfig

        fallback = [
            GalaxyServerConfig(
                name="galaxy",
                url="https://galaxy.ansible.com",
                username="u",
                password="p",
            ),
        ]
        old = srv._shared_state
        try:
            srv._shared_state = None
            with (
                patch(
                    "ansible_know.server.run_in_executor",
                    wraps=srv.run_in_executor,
                ) as mock_rie,
                patch(
                    "ansible_know.galaxy_config.load_galaxy_servers",
                    return_value=fallback,
                ) as mock_load,
            ):
                result = json.loads(await srv.resource_galaxy_servers())
            mock_rie.assert_called_once()
            assert mock_rie.call_args.args[0] is mock_load
            mock_load.assert_called_once_with()
        finally:
            srv._shared_state = old

        assert result == [
            {
                "name": "galaxy",
                "url": "https://galaxy.ansible.com",
                "auth": "basic",
                "validate_certs": True,
            },
        ]
        assert "username" not in result[0]
        assert "password" not in result[0]
        assert "token" not in result[0]


class TestPromptFunctions:
    def test_review_playbook_prompt(self):
        from ansible_know.server import review_playbook
        result = review_playbook("- hosts: all\n  tasks: []")
        assert "Review" in result
        assert "- hosts: all" in result

    def test_explain_module_prompt(self):
        from ansible_know.server import explain_module
        result = explain_module("ansible.builtin.copy")
        assert "ansible.builtin.copy" in result
        assert "get_module_doc" in result

    def test_generate_role_prompt(self):
        from ansible_know.server import generate_role
        result = generate_role("Install nginx", "ansible.builtin.package, ansible.builtin.service")
        assert "Install nginx" in result
        assert "ansible.builtin.package" in result

    def test_find_collection_prompt(self):
        from ansible_know.server import find_collection
        result = find_collection("NetBox DCIM")
        assert "NetBox DCIM" in result
        assert "search_collections" in result
        assert "ensure_collection" in result


class TestParseVersion:
    def test_simple_version(self):
        from ansible_know.server import _parse_version
        assert _parse_version("0.3.2") == (0, 3, 2)

    def test_major_version(self):
        from ansible_know.server import _parse_version
        assert _parse_version("1.0.0") == (1, 0, 0)

    def test_invalid_version(self):
        from ansible_know.server import _parse_version
        assert _parse_version("abc") == (0,)

    def test_empty_string(self):
        from ansible_know.server import _parse_version
        assert _parse_version("") == (0,)

    def test_dev_version(self):
        from ansible_know.server import _parse_version
        assert _parse_version("0.4.0.dev0") == (0, 4, 0)

    def test_prerelease_versions(self):
        from ansible_know.server import _parse_version
        assert _parse_version("0.4.0a1") == (0, 4, 0)
        assert _parse_version("0.4.0rc1") == (0, 4, 0)
        assert _parse_version("0.4.0.post1") == (0, 4, 0)

    def test_comparison(self):
        from ansible_know.server import _parse_version
        assert _parse_version("0.4.0") > _parse_version("0.3.2")
        assert _parse_version("0.3.2") == _parse_version("0.3.2")
        assert not (_parse_version("0.3.2") > _parse_version("0.4.0"))

    def test_dev_not_outdated_by_older_stable(self):
        from ansible_know.server import _parse_version
        assert not (_parse_version("0.3.2") > _parse_version("0.4.0.dev0"))


class TestIsStable:
    def test_stable_versions(self):
        from ansible_know.server import _is_stable
        assert _is_stable("0.3.2") is True
        assert _is_stable("1.0.0") is True

    def test_prerelease_versions(self):
        from ansible_know.server import _is_stable
        assert _is_stable("0.4.0.dev0") is False
        assert _is_stable("0.4.0a1") is False
        assert _is_stable("0.4.0b0") is False
        assert _is_stable("0.4.0rc1") is False
        assert _is_stable("0.4.0.post1") is False

    def test_empty(self):
        from ansible_know.server import _is_stable
        assert _is_stable("") is False


class TestCheckPypiVersion:
    @pytest.mark.asyncio
    async def test_returns_version_info_when_outdated(self, monkeypatch):
        from ansible_know.server import _check_pypi_version

        monkeypatch.delenv("ANSIBLE_KNOW_SKIP_UPDATE_CHECK", raising=False)

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"info": {"version": "99.0.0"}}
        mock_resp.raise_for_status.return_value = None

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_resp

        result = await _check_pypi_version(mock_client)
        assert result is not None
        assert result["latest"] == "99.0.0"
        assert result["outdated"] is True
        assert "upgrade_command" in result
        mock_client.get.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_returns_not_outdated_when_current(self, monkeypatch):
        from ansible_know.server import _VERSION, _check_pypi_version

        monkeypatch.delenv("ANSIBLE_KNOW_SKIP_UPDATE_CHECK", raising=False)

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"info": {"version": _VERSION}}
        mock_resp.raise_for_status.return_value = None

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_resp

        result = await _check_pypi_version(mock_client)
        assert result is not None
        assert result["outdated"] is False
        mock_client.get.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_returns_none_on_network_error(self, monkeypatch):
        from ansible_know.server import _check_pypi_version

        # Must actually exercise the fetch: without delenv, the conftest
        # default makes this return before the client is awaited
        # (#298 review).
        monkeypatch.delenv("ANSIBLE_KNOW_SKIP_UPDATE_CHECK", raising=False)
        mock_client = AsyncMock()
        mock_client.get.side_effect = httpx.ConnectError("no network")

        result = await _check_pypi_version(mock_client)
        assert result is None
        mock_client.get.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", ["1", "true", "yes"])
    async def test_returns_none_when_skip_env_set(self, monkeypatch, value):
        from ansible_know.server import _check_pypi_version

        monkeypatch.setenv("ANSIBLE_KNOW_SKIP_UPDATE_CHECK", value)
        mock_client = AsyncMock()
        result = await _check_pypi_version(mock_client)
        assert result is None
        mock_client.get.assert_not_called()

    @pytest.mark.asyncio
    async def test_returns_none_on_empty_version(self, monkeypatch):
        from ansible_know.server import _check_pypi_version

        monkeypatch.delenv("ANSIBLE_KNOW_SKIP_UPDATE_CHECK", raising=False)

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"info": {"version": ""}}
        mock_resp.raise_for_status.return_value = None

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_resp

        result = await _check_pypi_version(mock_client)
        assert result is None

    @pytest.mark.asyncio
    async def test_ignores_prerelease_from_pypi(self, monkeypatch):
        from ansible_know.server import _check_pypi_version

        monkeypatch.delenv("ANSIBLE_KNOW_SKIP_UPDATE_CHECK", raising=False)

        mock_resp = MagicMock()
        mock_resp.json.return_value = {"info": {"version": "0.4.0rc1"}}
        mock_resp.raise_for_status.return_value = None

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_resp

        result = await _check_pypi_version(mock_client)
        assert result is None


class TestMaybeWarnUpgrade:
    @pytest.mark.asyncio
    async def test_warns_when_outdated(self, caplog):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _maybe_warn_upgrade
        from ansible_know.state import ServerState, SharedState

        version_info = {
            "installed": "0.3.2", "latest": "0.4.0",
            "outdated": True, "upgrade_command": "uvx --upgrade ansible-know-mcp",
        }
        state = ServerState(collection_manager=CollectionManager())
        shared = SharedState(version_info=version_info)
        mock_ctx = _make_mock_ctx(state, shared)

        with caplog.at_level("WARNING", logger="ansible_know"):
            await _maybe_warn_upgrade(mock_ctx)
        mock_ctx.warning.assert_not_called()
        assert any("outdated" in r.message for r in caplog.records)
        assert state.upgrade_warned is True

    @pytest.mark.asyncio
    async def test_warns_only_once(self, caplog):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _maybe_warn_upgrade
        from ansible_know.state import ServerState, SharedState

        version_info = {
            "installed": "0.3.2", "latest": "0.4.0",
            "outdated": True, "upgrade_command": "uvx --upgrade ansible-know-mcp",
        }
        state = ServerState(collection_manager=CollectionManager())
        shared = SharedState(version_info=version_info)
        mock_ctx = _make_mock_ctx(state, shared)

        with caplog.at_level("WARNING", logger="ansible_know"):
            await _maybe_warn_upgrade(mock_ctx)
            caplog.clear()
            await _maybe_warn_upgrade(mock_ctx)
        assert not caplog.records

    @pytest.mark.asyncio
    async def test_no_warn_when_current(self):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _maybe_warn_upgrade
        from ansible_know.state import ServerState, SharedState

        version_info = {
            "installed": "0.3.2", "latest": "0.3.2",
            "outdated": False, "upgrade_command": "uvx --upgrade ansible-know-mcp",
        }
        state = ServerState(collection_manager=CollectionManager())
        shared = SharedState(version_info=version_info)
        mock_ctx = _make_mock_ctx(state, shared)

        await _maybe_warn_upgrade(mock_ctx)
        mock_ctx.warning.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_warn_when_check_failed(self):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _maybe_warn_upgrade
        from ansible_know.state import ServerState, SharedState

        state = ServerState(collection_manager=CollectionManager())
        shared = SharedState(version_info=None)
        mock_ctx = _make_mock_ctx(state, shared)

        await _maybe_warn_upgrade(mock_ctx)
        mock_ctx.warning.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_warn_when_no_ctx(self):
        from ansible_know.server import _maybe_warn_upgrade
        await _maybe_warn_upgrade(None)

    @pytest.mark.asyncio
    async def test_upgrade_notice_uses_stderr_not_ctx_warning(self, caplog, monkeypatch):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _maybe_warn_upgrade
        from ansible_know.state import SessionManager, SharedState

        _patch_local(monkeypatch, True)
        shared = SharedState(
            version_info={
                "installed": "0.1.0", "latest": "0.2.0",
                "outdated": True, "upgrade_command": "pip install -U ansible-know-mcp",
            }
        )
        ctx = _make_mock_ctx(None, shared)
        ctx.lifespan_context["sessions"] = SessionManager(shared, collection_factory=CollectionManager)

        with caplog.at_level("WARNING", logger="ansible_know"):
            await _maybe_warn_upgrade(ctx)
        assert any("outdated" in r.message for r in caplog.records)
        ctx.warning.assert_not_called()

        caplog.clear()
        with caplog.at_level("WARNING", logger="ansible_know"):
            await _maybe_warn_upgrade(ctx)
        assert not caplog.records


class TestServerVersionResource:
    def test_returns_installed_version_without_pypi_check(self):
        import ansible_know.server as srv
        from ansible_know.state import SharedState

        shared = SharedState()
        old = srv._shared_state
        try:
            srv._shared_state = shared
            result = json.loads(srv.resource_server_version())
            assert result["installed"] == srv._VERSION
            assert result["latest"] is None
            assert result["outdated"] is None
        finally:
            srv._shared_state = old

    def test_returns_pypi_info_when_available(self):
        import ansible_know.server as srv
        from ansible_know.state import SharedState

        shared = SharedState(
            version_info={
                "installed": "0.3.2",
                "latest": "0.4.0",
                "outdated": True,
                "upgrade_command": "uvx --upgrade ansible-know-mcp",
            },
        )
        old = srv._shared_state
        try:
            srv._shared_state = shared
            result = json.loads(srv.resource_server_version())
            assert result["installed"] == "0.3.2"
            assert result["latest"] == "0.4.0"
            assert result["outdated"] is True
        finally:
            srv._shared_state = old


class TestSearchCollectionsTool:
    """Tool-level tests mock resolution.search_galaxy_collections.

    Default config has multiple Galaxy servers, so a class-level
    GalaxyClient.search_collections mock fires once per server.
    """

    @pytest.mark.asyncio
    async def test_returns_results(self):
        mock_result = {
            "query": "netbox",
            "count": 1,
            "collections": [
                {
                    "namespace": "netbox.netbox",
                    "description": "Ansible modules for NetBox",
                    "tags": ["dcim", "ipam"],
                    "download_count": 11999959,
                    "latest_version": "3.23.0",
                    "module_count": 88,
                    "deprecated": False,
                    "signed": False,
                }
            ],
        }
        with patch(
            "ansible_know.resolution.search_galaxy_collections",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            from ansible_know.server import search_collections
            result = await search_collections("netbox")
        assert result["count"] == 1
        assert result["collections"][0]["namespace"] == "netbox.netbox"

    @pytest.mark.asyncio
    async def test_with_tags(self):
        mock_result = {"query": "network", "count": 0, "collections": []}
        with patch(
            "ansible_know.resolution.search_galaxy_collections",
            new_callable=AsyncMock,
            return_value=mock_result,
        ) as mock_search:
            from ansible_know.server import search_collections
            result = await search_collections("network", tags="networking,cloud")
        mock_search.assert_called_once_with(
            "network",
            tags="networking,cloud",
            http_client=ANY,
            galaxy_servers=ANY,
            client_factory=ANY,
        )
        assert result["count"] == 0

    @pytest.mark.asyncio
    async def test_rejects_empty_query(self):
        from ansible_know.server import search_collections
        result = await search_collections("")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_rejects_long_query(self):
        from ansible_know.server import search_collections
        result = await search_collections("a" * 501)
        assert "error" in result

    @pytest.mark.asyncio
    async def test_rejects_invalid_tags(self):
        from ansible_know.server import search_collections
        result = await search_collections("netbox", tags="valid,tags&inject=bad")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_rejects_long_tags(self):
        from ansible_know.server import search_collections
        result = await search_collections("netbox", tags="a" * 501)
        assert "error" in result

    @pytest.mark.asyncio
    async def test_handles_galaxy_error(self):
        from ansible_know.errors import GalaxyError
        with patch(
            "ansible_know.resolution.search_galaxy_collections",
            new_callable=AsyncMock,
            side_effect=GalaxyError("timeout"),
        ):
            from ansible_know.server import search_collections
            result = await search_collections("netbox")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_works_remote_without_handle(self, monkeypatch):
        # Discovery tool reads only shared galaxy_servers; it must work on a
        # remote connection WITHOUT a handle (no ensure_collection first).
        from ansible_know.server import search_collections
        from ansible_know.state import SharedState

        _patch_local(monkeypatch, False)  # remote
        ctx = _make_mock_ctx(None, SharedState())
        mock_result = {"query": "netbox", "count": 1, "collections": []}
        with patch(
            "ansible_know.resolution.search_galaxy_collections",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await search_collections("netbox", ctx=ctx)
        assert "error" not in result
        assert result["count"] == 1


class TestSearchStandaloneRolesTool:
    @pytest.mark.asyncio
    async def test_returns_results(self):
        mock_result = {
            "query": "rhel9_cis",
            "count": 1,
            "roles": [{"role_name": "ansible-lockdown.rhel9_cis", "download_count": 9}],
        }
        with patch(
            "ansible_know.resolution.search_standalone_roles",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            from ansible_know.server import search_standalone_roles
            result = await search_standalone_roles("rhel9_cis")
        assert result["count"] == 1

    @pytest.mark.asyncio
    async def test_rejects_empty_query(self):
        from ansible_know.server import search_standalone_roles
        result = await search_standalone_roles("")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_handles_galaxy_error(self):
        from ansible_know.errors import GalaxyError
        with patch(
            "ansible_know.resolution.search_standalone_roles",
            new_callable=AsyncMock,
            side_effect=GalaxyError("timeout"),
        ):
            from ansible_know.server import search_standalone_roles
            result = await search_standalone_roles("cis")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_works_remote_without_handle(self, monkeypatch):
        # Discovery tool reads only shared galaxy_servers; works on remote
        # without a handle.
        from ansible_know.server import search_standalone_roles
        from ansible_know.state import SharedState

        _patch_local(monkeypatch, False)  # remote
        ctx = _make_mock_ctx(None, SharedState())
        mock_result = {"query": "cis", "count": 1, "roles": []}
        with patch(
            "ansible_know.resolution.search_standalone_roles",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await search_standalone_roles("cis", ctx=ctx)
        assert "error" not in result
        assert result["count"] == 1


class TestGetStandaloneRoleDocTool:
    @pytest.mark.asyncio
    async def test_returns_doc(self):
        mock_result = {
            "role_name": "ansible-lockdown.rhel9_cis",
            "content_type": "standalone_role",
            "doc_source": "galaxy_v1_readme",
            "entry_points": {"main": {"description": "", "options": []}},
        }
        with patch(
            "ansible_know.resolution.resolve_standalone_role_doc",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            from ansible_know.server import get_standalone_role_doc
            result = await get_standalone_role_doc("ansible-lockdown.rhel9_cis")
        assert result["content_type"] == "standalone_role"

    @pytest.mark.asyncio
    async def test_works_remote_without_handle(self, monkeypatch):
        # Discovery tool reads only shared galaxy_servers; works on remote
        # without a handle.
        from ansible_know.server import get_standalone_role_doc
        from ansible_know.state import SharedState

        _patch_local(monkeypatch, False)  # remote
        ctx = _make_mock_ctx(None, SharedState())
        mock_result = {
            "role_name": "ansible-lockdown.rhel9_cis",
            "content_type": "standalone_role",
            "doc_source": "galaxy_v1_readme",
            "entry_points": {"main": {"description": "", "options": []}},
        }
        with patch(
            "ansible_know.resolution.resolve_standalone_role_doc",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await get_standalone_role_doc("ansible-lockdown.rhel9_cis", ctx=ctx)
        assert "error" not in result
        assert result["content_type"] == "standalone_role"

    @pytest.mark.asyncio
    async def test_rejects_three_part_fqcn(self):
        from ansible_know.server import get_standalone_role_doc
        result = await get_standalone_role_doc(
            "fedora.linux_system_roles.timesync",
        )
        assert "error" in result
        assert "get_role_doc" in result["error"]

    @pytest.mark.asyncio
    async def test_get_role_doc_still_requires_three_part(self):
        from ansible_know.server import get_role_doc
        result = await get_role_doc("ansible-lockdown.rhel9_cis")
        assert "error" in result


class TestLifespanHttpClient:
    @pytest.mark.asyncio
    async def test_get_module_doc_passes_lifespan_http_client(self, mock_ansible_doc):
        from ansible_know.collections import CollectionManager
        from ansible_know.state import ServerState, SharedState

        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_DOC)
        mock_client = AsyncMock()
        state = ServerState(collection_manager=CollectionManager())
        shared = SharedState()
        mock_ctx = _make_mock_ctx(state, shared, http_client=mock_client)

        with patch("ansible_know.resolution.resolve_module_doc") as mock_resolve:
            mock_resolve.return_value = {
                "module_name": "ansible.builtin.package",
                "short_description": "Generic OS package manager",
                "params": [], "examples": "",
                "is_api_module": False,
                "content_type": "module",
                "doc_source": "local",
            }
            from ansible_know.server import get_module_doc
            await get_module_doc("ansible.builtin.package", ctx=mock_ctx)

        args, kwargs = mock_resolve.call_args
        assert args == ("ansible.builtin.package",)
        assert kwargs["http_client"] is mock_client
        assert kwargs["galaxy_servers"] == []
        assert kwargs["client_factory"] is not None

    @pytest.mark.asyncio
    async def test_search_collections_passes_lifespan_http_client(self):
        from ansible_know.collections import CollectionManager
        from ansible_know.state import ServerState, SharedState

        mock_client = AsyncMock()
        state = ServerState(collection_manager=CollectionManager())
        shared = SharedState()
        mock_ctx = _make_mock_ctx(state, shared, http_client=mock_client)

        mock_result = {"query": "test", "count": 0, "collections": []}
        with patch("ansible_know.galaxy.GalaxyClient.from_config") as mock_from_config:
            mock_gc = AsyncMock()
            mock_gc.search_collections.return_value = mock_result
            mock_gc.__aenter__ = AsyncMock(return_value=mock_gc)
            mock_gc.__aexit__ = AsyncMock(return_value=False)
            mock_from_config.return_value = mock_gc
            from ansible_know.server import search_collections
            result = await search_collections("test", ctx=mock_ctx)

        assert result["count"] == 0

    @pytest.mark.asyncio
    async def test_validate_certs_false_skips_shared_client(self):
        from ansible_know.collections import CollectionManager
        from ansible_know.galaxy_config import GalaxyServerConfig
        from ansible_know.state import ServerState, SharedState

        mock_client = AsyncMock()
        server = GalaxyServerConfig(
            name="private_hub",
            url="https://hub.internal.com/api/galaxy",
            token="secret",
            validate_certs=False,
        )
        state = ServerState(collection_manager=CollectionManager())
        # search_collections is a discovery tool: it reads galaxy_servers from
        # SharedState, not per-session ServerState.
        shared = SharedState(galaxy_servers=[server])
        mock_ctx = _make_mock_ctx(state, shared, http_client=mock_client)

        mock_result = {"query": "test", "count": 0, "collections": []}
        with patch("ansible_know.galaxy.GalaxyClient.from_config") as mock_from_config:
            mock_gc = AsyncMock()
            mock_gc.search_collections.return_value = mock_result
            mock_gc.__aenter__ = AsyncMock(return_value=mock_gc)
            mock_gc.__aexit__ = AsyncMock(return_value=False)
            mock_from_config.return_value = mock_gc
            from ansible_know.server import search_collections
            await search_collections("test", ctx=mock_ctx)

        mock_from_config.assert_called_once()
        call_kwargs = mock_from_config.call_args
        assert call_kwargs[0][0] == server
        assert call_kwargs[1]["http_client"] is None

    @pytest.mark.asyncio
    async def test_validate_certs_true_uses_shared_client(self):
        from ansible_know.collections import CollectionManager
        from ansible_know.galaxy_config import GalaxyServerConfig
        from ansible_know.state import ServerState, SharedState

        mock_client = AsyncMock()
        server = GalaxyServerConfig(
            name="public_galaxy",
            url="https://galaxy.ansible.com",
            validate_certs=True,
        )
        state = ServerState(collection_manager=CollectionManager())
        # search_collections is a discovery tool: it reads galaxy_servers from
        # SharedState, not per-session ServerState.
        shared = SharedState(galaxy_servers=[server])
        mock_ctx = _make_mock_ctx(state, shared, http_client=mock_client)

        mock_result = {"query": "test", "count": 0, "collections": []}
        with patch("ansible_know.galaxy.GalaxyClient.from_config") as mock_from_config:
            mock_gc = AsyncMock()
            mock_gc.search_collections.return_value = mock_result
            mock_gc.__aenter__ = AsyncMock(return_value=mock_gc)
            mock_gc.__aexit__ = AsyncMock(return_value=False)
            mock_from_config.return_value = mock_gc
            from ansible_know.server import search_collections
            await search_collections("test", ctx=mock_ctx)

        mock_from_config.assert_called_once()
        call_kwargs = mock_from_config.call_args
        assert call_kwargs[0][0] == server
        assert call_kwargs[1]["http_client"] is mock_client

    @pytest.mark.asyncio
    async def test_tools_work_without_ctx(self, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_DOC)
        from ansible_know.server import get_module_doc
        result = await get_module_doc("ansible.builtin.package")
        assert result["doc_source"] == "local"


class TestGetRoleDocTool:
    @pytest.mark.asyncio
    async def test_local_resolution(self, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_ROLE_DOC)
        from ansible_know.server import get_role_doc
        result = await get_role_doc("fedora.linux_system_roles.gfs2")
        assert result["role_name"] == "fedora.linux_system_roles.gfs2"
        assert result["content_type"] == "role"
        assert result["doc_source"] == "local"
        assert "main" in result["entry_points"]

    @pytest.mark.asyncio
    async def test_galaxy_fallback_on_empty_doc(self, mock_ansible_doc):
        mock_ansible_doc.return_value = "{}"
        galaxy_role_meta = {
            "role_name": "fedora.linux_system_roles.timesync",
            "short_description": "Configure time synchronization",
            "entry_points": {
                "main": {"description": "Configure time sync", "options": []},
            },
            "dependencies": [],
            "examples": "",
        }
        galaxy_meta = {"doc_source": "galaxy", "doc_version": "1.121.0", "doc_warning": "parsed from README"}

        with patch(
            "ansible_know.galaxy.GalaxyClient.fetch_role_doc",
            return_value=(galaxy_role_meta, galaxy_meta),
        ):
            from ansible_know.server import get_role_doc
            result = await get_role_doc("fedora.linux_system_roles.timesync")

        assert result["doc_source"] == "galaxy_readme"
        assert result["content_type"] == "role"

    @pytest.mark.asyncio
    async def test_graceful_degradation(self, mock_ansible_doc):
        mock_ansible_doc.return_value = "{}"
        from ansible_know.errors import GalaxyError

        with patch(
            "ansible_know.galaxy.GalaxyClient.fetch_role_doc",
            side_effect=GalaxyError("not found"),
        ):
            from ansible_know.server import get_role_doc
            result = await get_role_doc("some.col.missing_role")

        assert result["doc_source"] == "unavailable"
        assert "error" in result

    @pytest.mark.asyncio
    async def test_validation_error(self):
        from ansible_know.server import get_role_doc
        result = await get_role_doc("invalid")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_cached_missing_collection_skips_local(self, mock_ansible_doc):
        from ansible_know.collections import CollectionManager
        from ansible_know.state import ServerState, SharedState

        state = ServerState(collection_manager=CollectionManager())
        state.missing_collections.add("some.col")
        shared = SharedState()
        mock_ctx = _make_mock_ctx(state, shared)

        galaxy_role_meta = {
            "role_name": "some.col.role",
            "short_description": "A role",
            "entry_points": {"main": {"description": "", "options": []}},
            "dependencies": [],
            "examples": "",
        }
        galaxy_meta = {"doc_source": "galaxy", "doc_version": "1.0.0"}

        with patch(
            "ansible_know.galaxy.GalaxyClient.fetch_role_doc",
            return_value=(galaxy_role_meta, galaxy_meta),
        ):
            from ansible_know.server import get_role_doc
            result = await get_role_doc("some.col.role", ctx=mock_ctx)

        mock_ansible_doc.assert_not_called()
        assert result["doc_source"] == "galaxy_readme"

        assert "ansible.builtin" not in state.missing_collections


class TestGenerateRoleSkillTool:
    @pytest.mark.asyncio
    async def test_generates_role_skill(self, tmp_path, mock_ansible_doc, monkeypatch):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_ROLE_DOC)
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        from ansible_know.server import generate_role_skill
        result = await generate_role_skill("fedora.linux_system_roles.gfs2")
        assert "fedora.linux_system_roles.gfs2" in result
        assert (tmp_path / "fedora-linux-system-roles" / "gfs2" / "SKILL.md").exists()
        assert (tmp_path / "fedora-linux-system-roles" / "gfs2" / "assets" / "playbook.yml").exists()
        assert not (tmp_path / "fedora-linux-system-roles" / "gfs2" / "scripts").exists()

    @pytest.mark.asyncio
    async def test_validation_error(self):
        from ansible_know.server import generate_role_skill
        result = await generate_role_skill("invalid")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_galaxy_fallback(self, tmp_path, mock_ansible_doc, monkeypatch):
        mock_ansible_doc.return_value = "{}"
        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)

        galaxy_role_meta = {
            "role_name": "fedora.linux_system_roles.timesync",
            "short_description": "Configure time synchronization",
            "entry_points": {
                "main": {
                    "description": "Configure time sync",
                    "options": [
                        {
                            "name": "timesync_ntp_servers",
                            "type": "list",
                            "required": False,
                            "default": "[]",
                            "description": "NTP servers",
                        }
                    ],
                },
            },
            "dependencies": [],
            "examples": "",
        }
        galaxy_meta = {"doc_source": "galaxy", "doc_version": "1.121.0", "doc_warning": "parsed from README"}

        with patch(
            "ansible_know.galaxy.GalaxyClient.fetch_role_doc",
            return_value=(galaxy_role_meta, galaxy_meta),
        ):
            from ansible_know.server import generate_role_skill
            result = await generate_role_skill("fedora.linux_system_roles.timesync")

        assert "fedora.linux_system_roles.timesync" in result
        assert (tmp_path / "fedora-linux-system-roles" / "timesync" / "SKILL.md").exists()


class TestGetCollectionManifestWithRoles:
    @pytest.mark.parametrize("existing_manifest", [False, True])
    async def test_manifest_inspection_never_reads_or_writes_project_cache(
        self, mock_ansible_doc, tmp_path, monkeypatch, existing_manifest,
    ):
        from ansible_know.server import get_collection_manifest

        monkeypatch.setattr("ansible_know.config.SKILLS_DIR", tmp_path)
        monkeypatch.setattr("ansible_know.collection_manifest.SKILLS_DIR", tmp_path)
        if existing_manifest:
            folder = tmp_path / "ansible-builtin"
            folder.mkdir()
            (folder / "MANIFEST.json").write_text(json.dumps({"collection": "unrelated.private", "module_count": 99}))
        before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

        def docs(*args, **kwargs):
            if "-t" in args and "role" in args:
                return "{}"
            if "--list" in args:
                return json.dumps(SAMPLE_MODULE_LIST)
            return json.dumps(sample_batch_module_docs())

        mock_ansible_doc.side_effect = docs
        with patch("ansible_know.collection_manifest.write_manifest") as write:
            result = await get_collection_manifest("ansible.builtin")
        assert "error" not in result
        assert result["collection"] == "ansible.builtin"
        assert result["module_count"] == 4
        write.assert_not_called()
        after = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
        assert after == before

    @pytest.mark.asyncio
    async def test_manifest_includes_roles(self, mock_ansible_doc):
        call_count = 0

        def side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if "-t" in args and "role" in args and "--list" in args:
                return json.dumps(SAMPLE_ROLE_LIST)
            if "--list" in args:
                return json.dumps(SAMPLE_MODULE_LIST)
            return json.dumps(sample_batch_module_docs())

        mock_ansible_doc.side_effect = side_effect

        from ansible_know.server import get_collection_manifest
        result = await get_collection_manifest("fedora.linux_system_roles")

        assert "roles" in result
        assert "role_count" in result

    @pytest.mark.asyncio
    async def test_manifest_batches_module_doc_fetches(self, mock_ansible_doc):
        """Manifest generation must use one ansible-doc call for N modules."""

        def side_effect(*args, **kwargs):
            if "-t" in args and "role" in args and "--list" in args:
                return json.dumps({})
            if "--list" in args:
                return json.dumps(SAMPLE_MODULE_LIST)
            return json.dumps(sample_batch_module_docs())

        mock_ansible_doc.side_effect = side_effect

        from ansible_know.server import get_collection_manifest
        result = await get_collection_manifest("ansible.builtin")

        assert "error" not in result
        assert result["module_count"] == 4
        doc_calls = [
            c for c in mock_ansible_doc.call_args_list
            if "--list" not in c.args and "-t" not in c.args
        ]
        assert len(doc_calls) == 1
        assert set(SAMPLE_MODULE_LIST).issubset(set(doc_calls[0].args))

    @pytest.mark.asyncio
    async def test_search_collections_has_role_count(self):
        mock_result = {
            "query": "linux",
            "count": 1,
            "collections": [
                {
                    "namespace": "fedora.linux_system_roles",
                    "description": "Linux system roles",
                    "tags": [],
                    "download_count": 2600000,
                    "latest_version": "1.121.0",
                    "module_count": 27,
                    "role_count": 43,
                    "deprecated": False,
                    "signed": False,
                }
            ],
        }
        with patch(
            "ansible_know.resolution.search_galaxy_collections",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            from ansible_know.server import search_collections
            result = await search_collections("linux")
        assert result["collections"][0]["role_count"] == 43


class TestPeriodicVersionCheck:
    @pytest.mark.asyncio
    async def test_updates_version_on_new_release(self):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _periodic_version_check
        from ansible_know.state import SessionManager, SharedState

        shared = SharedState(version_info={"installed": "0.3.0", "latest": "0.3.0", "outdated": False})
        sessions = SessionManager(shared, collection_factory=CollectionManager)
        new_info = {"installed": "0.3.0", "latest": "0.4.0", "outdated": True}

        call_count = 0

        async def fake_sleep(_):
            nonlocal call_count
            call_count += 1
            if call_count > 1:
                raise asyncio.CancelledError

        mock_client = MagicMock()
        mock_client.is_closed = False
        with patch("ansible_know.server._check_pypi_version", return_value=new_info):
            with patch("asyncio.sleep", side_effect=fake_sleep):
                with pytest.raises(asyncio.CancelledError):
                    await _periodic_version_check(mock_client, shared, sessions)

        assert shared.version_info["latest"] == "0.4.0"

    @pytest.mark.asyncio
    async def test_skips_when_check_returns_none(self):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _periodic_version_check
        from ansible_know.state import SessionManager, SharedState

        shared = SharedState(version_info={"installed": "0.3.0", "latest": "0.3.0", "outdated": False})
        sessions = SessionManager(shared, collection_factory=CollectionManager)

        call_count = 0

        async def fake_sleep(_):
            nonlocal call_count
            call_count += 1
            if call_count > 1:
                raise asyncio.CancelledError

        mock_client = MagicMock()
        mock_client.is_closed = False
        with patch("ansible_know.server._check_pypi_version", return_value=None):
            with patch("asyncio.sleep", side_effect=fake_sleep):
                with pytest.raises(asyncio.CancelledError):
                    await _periodic_version_check(mock_client, shared, sessions)

        # version_info unchanged when check returns None
        assert shared.version_info["latest"] == "0.3.0"

    @pytest.mark.asyncio
    async def test_no_update_when_same_version(self):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _periodic_version_check
        from ansible_know.state import SessionManager, SharedState

        shared = SharedState(version_info={"installed": "0.3.0", "latest": "0.3.0", "outdated": False})
        sessions = SessionManager(shared, collection_factory=CollectionManager)
        same_info = {"installed": "0.3.0", "latest": "0.3.0", "outdated": False}

        call_count = 0

        async def fake_sleep(_):
            nonlocal call_count
            call_count += 1
            if call_count > 1:
                raise asyncio.CancelledError

        mock_client = MagicMock()
        mock_client.is_closed = False
        with patch("ansible_know.server._check_pypi_version", return_value=same_info):
            with patch("asyncio.sleep", side_effect=fake_sleep):
                with pytest.raises(asyncio.CancelledError):
                    await _periodic_version_check(mock_client, shared, sessions)

        # Same version: on_version_update is called but upgrade_warned not reset
        assert shared.version_info["latest"] == "0.3.0"

    @pytest.mark.asyncio
    async def test_exits_when_client_closed(self):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _periodic_version_check
        from ansible_know.state import SessionManager, SharedState

        shared = SharedState(version_info={"installed": "0.3.0", "latest": "0.3.0", "outdated": False})
        sessions = SessionManager(shared, collection_factory=CollectionManager)

        mock_client = MagicMock()
        mock_client.is_closed = True

        async def fake_sleep(_):
            pass

        with patch("asyncio.sleep", side_effect=fake_sleep):
            await _periodic_version_check(mock_client, shared, sessions)

        assert shared.version_info["latest"] == "0.3.0"

    @pytest.mark.asyncio
    async def test_survives_unexpected_exception(self):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _periodic_version_check
        from ansible_know.state import SessionManager, SharedState

        shared = SharedState(version_info={"installed": "0.3.0", "latest": "0.3.0", "outdated": False})
        sessions = SessionManager(shared, collection_factory=CollectionManager)

        call_count = 0

        async def fake_sleep(_):
            nonlocal call_count
            call_count += 1
            if call_count > 2:
                raise asyncio.CancelledError

        mock_client = MagicMock()
        mock_client.is_closed = False
        with patch("ansible_know.server._check_pypi_version", side_effect=RuntimeError("boom")):
            with patch("asyncio.sleep", side_effect=fake_sleep):
                with pytest.raises(asyncio.CancelledError):
                    await _periodic_version_check(mock_client, shared, sessions)

        # Loop survived the exception and ran again (call_count > 2)
        assert call_count > 2
        assert shared.version_info["latest"] == "0.3.0"


async def test_get_state_local_uses_default_handle(monkeypatch):
    from ansible_know.collections import CollectionManager
    from ansible_know.server import _get_state
    from ansible_know.state import SessionManager, SharedState

    _patch_local(monkeypatch, True)
    sessions = SessionManager(SharedState(), collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, SharedState())
    ctx.lifespan_context["sessions"] = sessions
    s1 = await _get_state(ctx)  # no handle, proven local
    s2 = await _get_state(ctx)
    assert s1 is s2  # same default workspace


async def test_get_state_distinct_handles_isolated(monkeypatch):
    # remote: two minted handles get isolated state; each re-resolves via get-existing.
    from ansible_know.collections import CollectionManager
    from ansible_know.server import _get_state, _get_state_and_handle
    from ansible_know.state import SessionManager, SharedState

    _patch_local(monkeypatch, False)
    sessions = SessionManager(SharedState(), collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, SharedState())
    ctx.lifespan_context["sessions"] = sessions
    s1, h1 = await _get_state_and_handle(ctx, None, mint_if_missing=True)  # mint path creates
    s2, h2 = await _get_state_and_handle(ctx, None, mint_if_missing=True)
    assert h1 != h2
    assert s1 is not s2
    # an explicit minted handle re-resolves to the SAME state via get-existing
    assert await _get_state(ctx, h1) is s1
    assert await _get_state(ctx, h2) is s2
    assert await _get_state(ctx, h1) is not await _get_state(ctx, h2)


async def test_get_state_remote_without_handle_raises(monkeypatch):
    from ansible_know.collections import CollectionManager
    from ansible_know.errors import MissingHandleError
    from ansible_know.server import _get_state
    from ansible_know.state import SessionManager, SharedState

    _patch_local(monkeypatch, False)
    sessions = SessionManager(SharedState(), collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, SharedState())
    ctx.lifespan_context["sessions"] = sessions
    with pytest.raises(MissingHandleError):
        await _get_state(ctx)  # consumer path, no handle, remote


async def test_get_state_unknown_transport_requires_handle(monkeypatch):
    # fail-closed: detector cannot prove local -> treated as remote
    from ansible_know.collections import CollectionManager
    from ansible_know.errors import MissingHandleError
    from ansible_know.server import _get_state
    from ansible_know.state import SessionManager, SharedState

    _patch_local(monkeypatch, False)
    sessions = SessionManager(SharedState(), collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, SharedState())
    ctx.lifespan_context["sessions"] = sessions
    with pytest.raises(MissingHandleError):
        await _get_state(ctx)


async def test_get_state_wellformed_unminted_handle_errors_without_creating(monkeypatch):
    # authenticity (S1): explicit valid handle we never minted -> error, no session
    from ansible_know.collections import CollectionManager
    from ansible_know.errors import UnknownHandleError
    from ansible_know.server import _get_state
    from ansible_know.state import SessionManager, SharedState, mint_handle

    _patch_local(monkeypatch, False)
    sessions = SessionManager(SharedState(), collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, SharedState())
    ctx.lifespan_context["sessions"] = sessions
    with pytest.raises(UnknownHandleError):
        await _get_state(ctx, mint_handle())  # well-formed, never created
    assert sessions.session_count == 0


async def test_get_state_remote_rejects_explicit_default_handle(monkeypatch):
    # Finding 1: the shared default workspace is proven-local only. A remote
    # caller must not be able to seize it by passing collection_handle="default".
    from ansible_know.collections import CollectionManager
    from ansible_know.errors import MissingHandleError
    from ansible_know.server import _get_state
    from ansible_know.state import DEFAULT_HANDLE, SessionManager, SharedState

    _patch_local(monkeypatch, False)  # remote
    sessions = SessionManager(SharedState(), collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, SharedState())
    ctx.lifespan_context["sessions"] = sessions
    # Even if a local caller has already materialized the default workspace,
    # a remote request for it must be rejected.
    await sessions.get_or_create(DEFAULT_HANDLE)
    with pytest.raises(MissingHandleError):
        await _get_state(ctx, DEFAULT_HANDLE)


async def test_get_state_local_accepts_explicit_default_handle(monkeypatch):
    # Finding 1: a proven-local caller may still pass the default handle
    # explicitly and resolve the same shared workspace.
    from ansible_know.collections import CollectionManager
    from ansible_know.server import _get_state
    from ansible_know.state import DEFAULT_HANDLE, SessionManager, SharedState

    _patch_local(monkeypatch, True)  # proven local
    sessions = SessionManager(SharedState(), collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, SharedState())
    ctx.lifespan_context["sessions"] = sessions
    created = await _get_state(ctx)  # no handle -> creates DEFAULT_HANDLE session
    resolved = await _get_state(ctx, DEFAULT_HANDLE)  # explicit default -> same state
    assert resolved is created


async def test_get_state_rejects_malformed_handle(monkeypatch):
    from ansible_know.collections import CollectionManager
    from ansible_know.errors import InvalidHandleError
    from ansible_know.server import _get_state
    from ansible_know.state import SessionManager, SharedState

    _patch_local(monkeypatch, False)
    sessions = SessionManager(SharedState(), collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, SharedState())
    ctx.lifespan_context["sessions"] = sessions
    with pytest.raises(InvalidHandleError):
        await _get_state(ctx, "../etc/passwd")


async def test_get_state_mint_if_missing_returns_state(monkeypatch):
    from ansible_know.collections import CollectionManager
    from ansible_know.server import _get_state
    from ansible_know.state import SessionManager, SharedState

    _patch_local(monkeypatch, False)  # remote
    sessions = SessionManager(SharedState(), collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, SharedState())
    ctx.lifespan_context["sessions"] = sessions
    assert await _get_state(ctx, None, mint_if_missing=True) is not None  # ensure_collection path


async def test_maybe_warn_upgrade_best_effort_on_remote_without_handle(monkeypatch):
    # B1: the warning helper must NOT raise when the handle can't resolve
    from ansible_know.collections import CollectionManager
    from ansible_know.server import _maybe_warn_upgrade
    from ansible_know.state import SessionManager, SharedState

    _patch_local(monkeypatch, False)
    shared = SharedState(version_info={
        "installed": "0.1.0", "latest": "0.2.0", "outdated": True, "upgrade_command": "x",
    })
    sessions = SessionManager(shared, collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, shared)
    ctx.lifespan_context["sessions"] = sessions
    await _maybe_warn_upgrade(ctx)  # no handle, remote -> silently skips, no raise


async def test_maybe_warn_upgrade_swallows_unexpected_error(monkeypatch):
    # B1 hardening: best-effort must be TOTAL. An unexpected error from state
    # resolution (e.g. temp-dir creation failing on the proven-local path) must
    # NOT propagate out of the courtesy-notice helper and fail the tool.
    from ansible_know.collections import CollectionManager
    from ansible_know.server import _maybe_warn_upgrade
    from ansible_know.state import SessionManager, SharedState

    _patch_local(monkeypatch, True)  # proven local -> would route to get_or_create(DEFAULT_HANDLE)
    shared = SharedState(version_info={
        "installed": "0.1.0", "latest": "0.2.0", "outdated": True, "upgrade_command": "x",
    })
    sessions = SessionManager(shared, collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, shared)
    ctx.lifespan_context["sessions"] = sessions

    async def _boom(*args, **kwargs):
        raise OSError("temp dir creation failed")

    monkeypatch.setattr("ansible_know.server._get_state", _boom)

    await _maybe_warn_upgrade(ctx)  # unexpected OSError -> swallowed, no raise
    ctx.warning.assert_not_called()


async def test_maybe_warn_upgrade_total_best_effort_on_malformed_version_info(monkeypatch):
    # B (finding #3): best-effort must cover the WHOLE body, not just handle
    # resolution. A truthy version_info with outdated=True but missing
    # installed/latest/upgrade_command keys must NOT raise out of this helper,
    # which runs before each tool's own try block.
    from ansible_know.collections import CollectionManager
    from ansible_know.server import _maybe_warn_upgrade
    from ansible_know.state import SessionManager, SharedState

    _patch_local(monkeypatch, True)  # proven local -> resolves default state fine
    shared = SharedState(version_info={"outdated": True})  # missing the message keys
    sessions = SessionManager(shared, collection_factory=CollectionManager)
    ctx = _make_mock_ctx(None, shared)
    ctx.lifespan_context["sessions"] = sessions

    await _maybe_warn_upgrade(ctx)  # malformed version_info -> swallowed, no raise


def test_is_local_request_local_when_no_http_request(monkeypatch):
    # C (finding #1): the real detector, not _patch_local. The documented
    # "no active HTTP request" RuntimeError is the ONLY proven-local signal.
    from ansible_know.server import _is_local_request

    def _raise_runtime():
        raise RuntimeError("No active HTTP request found.")

    monkeypatch.setattr("fastmcp.server.dependencies.get_http_request", _raise_runtime)
    assert _is_local_request(None) is True


@pytest.mark.parametrize("error", [
    ValueError("unexpected"),
    RuntimeError("unexpected middleware failure"),
    RuntimeError(""),
    RuntimeError("No active HTTP request found"),
    RuntimeError("No active HTTP request found.\n"),
])
def test_is_local_request_fail_closed_on_unexpected_error(monkeypatch, error):
    # Only the exact documented absence signal is proven local.
    from ansible_know.server import _is_local_request

    def _raise_value():
        raise error

    monkeypatch.setattr("fastmcp.server.dependencies.get_http_request", _raise_value)
    assert _is_local_request(None) is False


@pytest.mark.parametrize("handle", [None, "default"])
def test_unexpected_transport_runtime_error_cannot_resolve_default(monkeypatch, handle):
    from ansible_know.errors import MissingHandleError
    from ansible_know.server import _resolve_handle

    with patch(
        "fastmcp.server.dependencies.get_http_request",
        side_effect=RuntimeError("unexpected middleware failure"),
    ):
        with pytest.raises(MissingHandleError):
            _resolve_handle(None, handle, mint_if_missing=False)


async def test_unexpected_transport_runtime_error_cannot_read_default_collections(monkeypatch):
    import ansible_know.server as srv

    manager = MagicMock()
    state = MagicMock()
    state.collection_manager.list_installed.return_value = {"private.collection": "1.0"}
    manager.get_existing = AsyncMock(return_value=state)
    monkeypatch.setattr(srv, "_session_manager", manager)
    with patch(
        "fastmcp.server.dependencies.get_http_request",
        side_effect=RuntimeError("unexpected middleware failure"),
    ):
        assert json.loads(await srv.resource_installed_collections()) == {}
    manager.get_existing.assert_not_awaited()


def test_is_local_request_remote_when_request_in_scope(monkeypatch):
    # C (finding #1): a request in scope (no raise) => remote/HTTP.
    from ansible_know.server import _is_local_request

    monkeypatch.setattr("fastmcp.server.dependencies.get_http_request", lambda: object())
    assert _is_local_request(None) is False


class TestGetStateSessionIsolation:
    @pytest.mark.asyncio
    async def test_different_sessions_get_different_state(self, monkeypatch):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _get_state_and_handle
        from ansible_know.state import SessionManager, SharedState

        _patch_local(monkeypatch, False)
        shared = SharedState()
        sessions = SessionManager(shared, collection_factory=CollectionManager)

        ctx = MagicMock()
        ctx.lifespan_context = {"shared": shared, "sessions": sessions, "http_client": None}

        # mint path creates two distinct handles/states; no explicit handle involved.
        state_a, handle_a = await _get_state_and_handle(ctx, None, mint_if_missing=True)
        state_b, handle_b = await _get_state_and_handle(ctx, None, mint_if_missing=True)
        assert handle_a != handle_b
        assert state_a is not state_b

    @pytest.mark.asyncio
    async def test_same_session_gets_same_state(self, monkeypatch):
        from ansible_know.collections import CollectionManager
        from ansible_know.server import _get_state, _get_state_and_handle
        from ansible_know.state import SessionManager, SharedState

        _patch_local(monkeypatch, False)
        shared = SharedState()
        sessions = SessionManager(shared, collection_factory=CollectionManager)

        ctx = MagicMock()
        ctx.lifespan_context = {"shared": shared, "sessions": sessions, "http_client": None}

        state_1, handle = await _get_state_and_handle(ctx, None, mint_if_missing=True)
        # re-presenting the same minted handle resolves via get-existing to the same state.
        state_2 = await _get_state(ctx, handle)
        assert state_1 is state_2

    @pytest.mark.asyncio
    async def test_none_ctx_returns_ephemeral(self):
        from ansible_know.server import _get_state

        state = await _get_state(None)
        assert state is not None
        assert state.collection_manager is not None
        # Each call returns a new ephemeral instance
        state_2 = await _get_state(None)
        assert state is not state_2


class TestClearCache:
    """Tests for the clear_cache tool."""

    @pytest.mark.asyncio
    async def test_clear_all(self):
        from ansible_know.server import clear_cache

        with patch("ansible_know.galaxy.clear_cache") as mock_galaxy, \
             patch("ansible_know.galaxy_v1.clear_cache") as mock_galaxy_v1, \
             patch("ansible_know.docs.clear_cache") as mock_docs:
            result = await clear_cache()

        assert result == {
            "cleared": [
                "galaxy_versions", "galaxy_blobs", "galaxy_search",
                "galaxy_details", "galaxy_v1", "doc_manifests", "doc_pages",
            ],
        }
        mock_galaxy.assert_called_once()
        mock_galaxy_v1.assert_called_once()
        mock_docs.assert_called_once()

    @pytest.mark.asyncio
    async def test_clear_galaxy_only(self):
        from ansible_know.server import clear_cache

        with patch("ansible_know.galaxy.clear_cache") as mock_galaxy, \
             patch("ansible_know.galaxy_v1.clear_cache") as mock_galaxy_v1, \
             patch("ansible_know.docs.clear_cache") as mock_docs:
            result = await clear_cache(scope="galaxy")

        assert result == {
            "cleared": [
                "galaxy_versions", "galaxy_blobs", "galaxy_search",
                "galaxy_details", "galaxy_v1",
            ],
        }
        mock_galaxy.assert_called_once()
        mock_galaxy_v1.assert_called_once()
        mock_docs.assert_not_called()

    @pytest.mark.asyncio
    async def test_clear_docs_only(self):
        from ansible_know.server import clear_cache

        with patch("ansible_know.galaxy.clear_cache") as mock_galaxy, \
             patch("ansible_know.galaxy_v1.clear_cache") as mock_galaxy_v1, \
             patch("ansible_know.docs.clear_cache") as mock_docs:
            result = await clear_cache(scope="docs")

        assert result == {"cleared": ["doc_manifests", "doc_pages"]}
        mock_galaxy.assert_not_called()
        mock_galaxy_v1.assert_not_called()
        mock_docs.assert_called_once()

    @pytest.mark.asyncio
    async def test_invalid_scope(self):
        from ansible_know.server import clear_cache

        result = await clear_cache(scope="invalid")

        assert "error" in result
        assert "Invalid scope" in result["error"]

    @pytest.mark.asyncio
    async def test_failure_returns_error_dict_not_raise(self):
        # The never-raise boundary (#195/#288): a failing cache clear must
        # return the documented error dict instead of propagating to the
        # Transport layer.
        from ansible_know.server import clear_cache

        with patch(
            "ansible_know.galaxy.clear_cache",
            side_effect=OSError("cache dir unwritable"),
        ):
            result = await clear_cache(scope="galaxy")

        assert "error" in result
        assert "cache dir unwritable" in result["error"]


class TestSearchPlugins:
    @pytest.mark.asyncio
    async def test_returns_matching_plugins(self):
        mock_results = {
            "netbox.netbox.nb_lookup": "Queries and returns elements from NetBox",
        }
        with patch("ansible_know.parser.search_plugins", return_value=mock_results):
            from ansible_know.server import search_plugins
            result = await search_plugins("netbox", plugin_type="lookup")
        assert "netbox.netbox.nb_lookup" in result

    @pytest.mark.asyncio
    async def test_validates_plugin_type(self):
        from ansible_know.server import search_plugins
        result = await search_plugins("test", plugin_type="bogus_type")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_empty_keyword_rejected(self):
        from ansible_know.server import search_plugins
        result = await search_plugins("", plugin_type="lookup")
        assert "error" in result


class TestGetPluginDoc:
    @pytest.mark.asyncio
    async def test_returns_plugin_metadata(self):
        mock_result = {
            "plugin_name": "netbox.netbox.nb_lookup",
            "plugin_type": "lookup",
            "short_description": "Queries NetBox",
            "params": [],
            "examples": "",
            "doc_source": "local",
            "content_type": "plugin",
        }
        with patch("ansible_know.resolution.resolve_plugin_doc", return_value=mock_result):
            from ansible_know.server import get_plugin_doc
            result = await get_plugin_doc("netbox.netbox.nb_lookup", "lookup")
        assert result["plugin_name"] == "netbox.netbox.nb_lookup"
        assert result["plugin_type"] == "lookup"

    @pytest.mark.asyncio
    async def test_validates_fqcn(self):
        from ansible_know.server import get_plugin_doc
        result = await get_plugin_doc("invalid", "lookup")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_validates_plugin_type(self):
        from ansible_know.server import get_plugin_doc
        result = await get_plugin_doc("ns.col.name", "bogus")
        assert "error" in result


class TestGeneratePluginSkill:
    @pytest.mark.asyncio
    async def test_returns_skill_content(self, tmp_path):
        mock_result = {
            "plugin_name": "netbox.netbox.nb_lookup",
            "plugin_type": "lookup",
            "short_description": "Queries NetBox",
            "params": [],
            "examples": "",
            "doc_source": "local",
            "content_type": "plugin",
        }
        with patch("ansible_know.resolution.resolve_plugin_doc", return_value=mock_result):
            with patch("ansible_know.skills.write_plugin_skill_package"):
                from ansible_know.server import generate_plugin_skill
                result = await generate_plugin_skill(
                    "netbox.netbox.nb_lookup", "lookup",
                )
        assert isinstance(result, str)
        assert "nb_lookup" in result


class TestGetPluginSkill:
    @pytest.mark.asyncio
    async def test_finds_plugin_skill_by_fqcn(self, tmp_path):
        skill_dir = tmp_path / "netbox-netbox" / "lookup-nb-lookup"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: netbox.netbox.nb_lookup\n---\nlookup skill")
        with patch("ansible_know.config.SKILLS_DIR", tmp_path):
            from ansible_know.server import get_skill
            result = await get_skill("netbox.netbox.nb_lookup")
        assert "lookup skill" in result

    @pytest.mark.asyncio
    async def test_module_skill_takes_precedence(self, tmp_path):
        # If both a module and plugin skill exist, module (direct name) wins
        mod_dir = tmp_path / "netbox-netbox" / "nb-lookup"
        mod_dir.mkdir(parents=True)
        (mod_dir / "SKILL.md").write_text("module skill")
        plugin_dir = tmp_path / "netbox-netbox" / "lookup-nb-lookup"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "SKILL.md").write_text("plugin skill")
        with patch("ansible_know.config.SKILLS_DIR", tmp_path):
            from ansible_know.server import get_skill
            result = await get_skill("netbox.netbox.nb_lookup")
        assert "module skill" in result


class TestListPluginSkills:
    @pytest.mark.asyncio
    async def test_strips_type_prefix_from_name(self, tmp_path):
        skill_dir = tmp_path / "netbox-netbox" / "lookup-nb-lookup"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: test\n---\n")
        with patch("ansible_know.config.SKILLS_DIR", tmp_path):
            from ansible_know.server import list_skills
            result = await list_skills(collection="netbox.netbox")
        names = [s["name"] for s in result]
        assert "netbox.netbox.nb_lookup" in names
        assert "netbox.netbox.lookup-nb-lookup" not in names


class TestResourceSkillsListPlugins:
    @pytest.mark.asyncio
    async def test_returns_fqcn_for_plugin_skills(self, tmp_path):
        skill_dir = tmp_path / "netbox-netbox" / "lookup-nb-lookup"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: test\n---\n")
        with patch("ansible_know.config.SKILLS_DIR", tmp_path):
            from ansible_know.server import resource_skills_list
            result = json.loads(await resource_skills_list())
        assert "netbox.netbox.nb_lookup" in result
        assert "lookup-nb-lookup" not in result


class TestGetCollectionDocsTool:
    @pytest.mark.asyncio
    async def test_returns_batch_docs(self, mock_ansible_doc):
        from ansible_know.server import get_collection_docs

        sample_result = {
            "modules": {
                "netbox.netbox.netbox_device": {
                    "module_name": "netbox.netbox.netbox_device",
                    "short_description": "Create, update or delete devices",
                    "params": [],
                    "examples": "",
                    "is_api_module": True,
                },
            },
            "doc_source": "galaxy",
            "doc_version": "3.23.0",
        }

        with patch(
            "ansible_know.resolution.resolve_collection_module_docs",
            new_callable=AsyncMock,
            return_value=sample_result,
        ):
            result = await get_collection_docs("netbox.netbox")

        assert "modules" in result
        assert "netbox.netbox.netbox_device" in result["modules"]
        assert result["doc_source"] == "galaxy"

    @pytest.mark.asyncio
    async def test_rejects_invalid_namespace(self):
        from ansible_know.server import get_collection_docs

        result = await get_collection_docs("invalid")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_rejects_fqcn_with_three_parts(self):
        from ansible_know.server import get_collection_docs

        result = await get_collection_docs("a.b.c")
        assert "error" in result


class TestFetchDocCopDispatch:
    COP_URL = (
        "https://raw.githubusercontent.com/redhat-cop/automation-good-practices"
        "/main/naming_conventions/README.adoc"
    )

    @pytest.mark.asyncio
    async def test_cop_url_calls_fetch_cop_content(self):
        from ansible_know.server import fetch_doc

        fake = {
            "content": "# Naming conventions\n",
            "title": "Naming conventions",
            "tokens": 4,
            "source_url": self.COP_URL,
        }
        with (
            patch(
                "ansible_know.docs.fetch_cop_content",
                new_callable=AsyncMock,
                return_value=fake,
            ) as mock_cop,
            patch(
                "ansible_know.docs.fetch_doc_content",
                new_callable=AsyncMock,
            ) as mock_rtd,
            patch(
                "ansible_know.redhat_docs.fetch_redhat_doc",
                new_callable=AsyncMock,
            ) as mock_rh,
        ):
            result = await fetch_doc(self.COP_URL)
        assert result["title"] == "Naming conventions"
        mock_cop.assert_awaited_once()
        mock_rtd.assert_not_called()
        mock_rh.assert_not_called()

    @pytest.mark.asyncio
    async def test_invalid_cop_url_returns_error_without_http(self):
        from ansible_know.server import fetch_doc

        with (
            patch(
                "ansible_know.docs.fetch_cop_content",
                new_callable=AsyncMock,
            ) as mock_cop,
            patch(
                "ansible_know.docs.fetch_doc_content",
                new_callable=AsyncMock,
            ) as mock_rtd,
        ):
            result = await fetch_doc(
                "https://raw.githubusercontent.com/octocat/Hello-World/master/README"
            )
        assert "error" in result
        mock_cop.assert_not_called()
        mock_rtd.assert_not_called()


class TestFetchDocRedhatDispatch:
    """fetch_doc routing: docs.redhat.com → nested client; validation first."""

    RH_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.7/install"
    )

    @pytest.mark.asyncio
    async def test_invalid_url_rejected_before_any_backend(self):
        """Non-allowlisted hosts must not reach the Red Hat or docs backends."""
        from ansible_know.server import fetch_doc

        with (
            patch(
                "ansible_know.redhat_docs.fetch_redhat_doc",
                new_callable=AsyncMock,
            ) as mock_rh,
            patch(
                "ansible_know.docs.fetch_doc_content",
                new_callable=AsyncMock,
            ) as mock_rtd,
            patch(
                "ansible_know.docs.fetch_cop_content",
                new_callable=AsyncMock,
            ) as mock_cop,
        ):
            result = await fetch_doc("https://evil.example/doc")
        assert "error" in result
        mock_rh.assert_not_called()
        mock_rtd.assert_not_called()
        mock_cop.assert_not_called()

    @pytest.mark.asyncio
    async def test_redhat_url_dispatches_public_fetch_with_http_client(self):
        from ansible_know.server import fetch_doc
        from ansible_know.state import SharedState

        shared = SharedState()
        ctx = _make_mock_ctx(None, shared)

        fake = {
            "content": "# Install\n\nSteps.",
            "title": "Install",
            "tokens": 4,
            "source_url": self.RH_URL,
        }
        with patch(
            "ansible_know.redhat_docs.fetch_redhat_doc",
            new_callable=AsyncMock,
            return_value=fake,
        ) as mock_rh:
            result = await fetch_doc(self.RH_URL, ctx=ctx)

        assert result == fake
        mock_rh.assert_awaited_once()
        kwargs = mock_rh.await_args.kwargs
        assert kwargs["url"] == self.RH_URL
        # No client argument — the nested MCP client was removed (#301).
        assert "client" not in kwargs
        assert "http_client" in kwargs

    @pytest.mark.asyncio
    async def test_ansible_url_selects_docs_backend_not_redhat(self):
        from ansible_know.server import fetch_doc

        fake = {
            "content": "# Lint rules\n",
            "title": "Lint rules",
            "tokens": 3,
            "source_url": "https://docs.ansible.com/projects/lint/",
        }
        with (
            patch(
                "ansible_know.docs.fetch_doc_content",
                new_callable=AsyncMock,
                return_value=fake,
            ) as mock_rtd,
            patch(
                "ansible_know.redhat_docs.fetch_redhat_doc",
                new_callable=AsyncMock,
            ) as mock_rh,
        ):
            result = await fetch_doc("https://docs.ansible.com/projects/lint/")
        assert result == fake
        mock_rtd.assert_awaited_once()
        mock_rh.assert_not_called()


class TestFetchDocMcpIsError:
    """Wire-level isError behavior for the Red Hat fallback path (#300)."""

    RH_URL = (
        "https://docs.redhat.com/en/documentation/"
        "red_hat_ansible_automation_platform/2.7/install"
    )

    @pytest.mark.asyncio
    async def test_fallback_success_is_not_flagged(self):
        from fastmcp import Client

        from ansible_know.server import mcp

        fake = {
            "content": "# Install\n\nSteps.",
            "title": "Install",
            "tokens": 4,
            "source_url": self.RH_URL,
        }
        with patch(
            "ansible_know.redhat_docs.fetch_redhat_doc",
            new_callable=AsyncMock,
            return_value=fake,
        ):
            async with Client(mcp) as client:
                res = await client.call_tool("fetch_doc", {"url": self.RH_URL})
        assert not res.is_error
        data = _extract_call_tool_data(res)
        assert set(data.keys()) == {"content", "title", "tokens", "source_url"}

    @pytest.mark.asyncio
    async def test_auth_and_retrieval_failure_is_flagged_with_guidance(self):
        from fastmcp import Client

        from ansible_know.server import mcp

        with patch(
            "ansible_know.redhat_docs.fetch_redhat_doc",
            new_callable=AsyncMock,
            side_effect=AnsibleKnowError(
                "Red Hat Docs MCP endpoint returned HTTP 401 and public HTML "
                "retrieval also failed (HTTP 403). Connect the GA MCP server: "
                "https://docs-mcp.api.redhat.com/mcp"
            ),
        ):
            async with Client(mcp) as client:
                res = await client.call_tool(
                    "fetch_doc", {"url": self.RH_URL}, raise_on_error=False,
                )
        assert res.is_error
        data = _extract_call_tool_data(res)
        assert "https://docs-mcp.api.redhat.com/mcp" in data["error"]
        assert json.loads(res.content[0].text) == res.structured_content


class TestReviewPlaybookCopHint:
    def test_review_playbook_mentions_cop_source(self):
        from ansible_know.server import review_playbook

        result = review_playbook("- hosts: all\n  tasks: []")
        assert "cop-good-practices" in result


class TestMcpIsErrorContract:
    """Wire-level isError regression tests for the MCP error contract (#276, #195).

    Handlers keep returning plain error dicts; the isError flag is applied
    at tool registration (see ``server._mcp_tool``), so these tests exercise
    the *registered* tools through the in-memory FastMCP client and inspect
    the wire-level ``isError`` field.
    """

    @pytest.mark.asyncio
    async def test_success_is_not_flagged(self, mock_ansible_doc):
        mock_ansible_doc.return_value = json.dumps(SAMPLE_MODULE_LIST)
        from fastmcp import Client

        from ansible_know.server import mcp

        async with Client(mcp) as client:
            res = await client.call_tool("search_modules", {"keyword": "redis"})
        assert not res.is_error
        data = _extract_call_tool_data(res)
        assert "error" not in data
        assert "community.general.redis" in data

    @pytest.mark.asyncio
    async def test_validation_error_is_flagged(self):
        from fastmcp import Client

        from ansible_know.server import mcp

        async with Client(mcp) as client:
            res = await client.call_tool(
                "get_module_doc", {"module_name": "not-an-fqcn"},
                raise_on_error=False,
            )
        assert res.is_error
        data = _extract_call_tool_data(res)
        assert "error" in data

    @pytest.mark.asyncio
    async def test_domain_error_is_flagged(self, mock_ansible_doc):
        mock_ansible_doc.side_effect = OSError("ansible-doc failed to spawn")
        from fastmcp import Client

        from ansible_know.server import mcp

        async with Client(mcp) as client:
            res = await client.call_tool(
                "search_modules", {"keyword": "redis"}, raise_on_error=False,
            )
        assert res.is_error
        data = _extract_call_tool_data(res)
        assert "ansible-doc failed to spawn" in data["error"]

    @pytest.mark.asyncio
    async def test_text_content_mirrors_error_payload(self, mock_ansible_doc):
        """Clients that ignore isError still get the documented error dict."""
        mock_ansible_doc.side_effect = OSError("ansible-doc failed to spawn")
        from fastmcp import Client

        from ansible_know.server import mcp

        async with Client(mcp) as client:
            res = await client.call_tool(
                "search_modules", {"keyword": "redis"}, raise_on_error=False,
            )
        assert res.is_error
        assert json.loads(res.content[0].text) == res.structured_content

    @pytest.mark.asyncio
    async def test_syntactically_valid_unknown_fqcn_reaches_galaxy_fallback(
        self, mock_ansible_doc,
    ):
        """foo.bar.nope is valid input: not rejected, keeps its payload (#276)."""
        from fastmcp import Client

        from ansible_know.server import mcp

        unavailable = {
            "module_name": "foo.bar.nope",
            "content_type": "module",
            "doc_source": "unavailable",
            "error": "No versions found for foo.bar on Galaxy.",
            "params": [],
        }
        with patch(
            "ansible_know.resolution.resolve_module_doc",
            new_callable=AsyncMock,
            return_value=unavailable,
        ):
            async with Client(mcp) as client:
                res = await client.call_tool(
                    "get_module_doc", {"module_name": "foo.bar.nope"},
                    raise_on_error=False,
                )
        assert res.is_error
        data = _extract_call_tool_data(res)
        # The structured payload is preserved alongside the error flag.
        assert data["module_name"] == "foo.bar.nope"
        assert data["doc_source"] == "unavailable"
        assert data["params"] == []
        assert "No versions found" in data["error"]

    @pytest.mark.asyncio
    async def test_unexpected_exception_flags_error_and_logs_traceback(
        self, mock_ansible_doc, caplog,
    ):
        """Programming defects stay visible in logs; clients get a sanitized dict."""
        mock_ansible_doc.side_effect = TypeError("boom at /home/leaks/secret")
        import logging

        from fastmcp import Client

        from ansible_know.server import mcp

        with caplog.at_level(logging.ERROR, logger="ansible_know"):
            async with Client(mcp) as client:
                res = await client.call_tool(
                    "search_modules", {"keyword": "redis"}, raise_on_error=False,
                )
        assert res.is_error
        data = _extract_call_tool_data(res)
        # Path redaction is preserved even on unexpected exceptions.
        assert "/home/leaks" not in data["error"]
        assert "<path>" in data["error"]
        defect_records = [
            r for r in caplog.records
            if "search_modules failed unexpectedly" in r.getMessage()
        ]
        assert defect_records, "unexpected exceptions must be logged at ERROR"
        assert defect_records[0].exc_info is not None, "traceback must be logged"


class TestFlagErrorResultsWrapper:
    """Unit tests for the registration-time isError wrapper."""

    @pytest.mark.asyncio
    async def test_flags_error_dict_preserving_payload(self):
        from fastmcp.tools import ToolResult

        from ansible_know.server import _flag_error_results

        payload = {
            "module_name": "x.y.z",
            "doc_source": "unavailable",
            "error": "boom",
        }

        @_flag_error_results
        async def handler():
            return payload

        res = await handler()
        assert isinstance(res, ToolResult)
        assert res.is_error
        assert res.structured_content == payload

    @pytest.mark.asyncio
    async def test_passes_through_partial_success_dicts(self):
        from ansible_know.server import _flag_error_results

        partial = {"succeeded": 1, "failed": 1, "total": 2}

        @_flag_error_results
        async def handler():
            return partial

        result = await handler()
        assert result is partial

    @pytest.mark.asyncio
    async def test_passes_through_success_dicts_and_strings(self):
        from ansible_know.server import _flag_error_results

        @_flag_error_results
        async def dict_handler():
            return {"cleared": ["galaxy"]}

        @_flag_error_results
        async def str_handler():
            return "# Skill"

        assert await dict_handler() == {"cleared": ["galaxy"]}
        assert await str_handler() == "# Skill"


class TestToolErrorClassifier:
    """Unit tests for the shared handler exception classifier (#195)."""

    def test_expected_failure_logs_sanitized_message(self, caplog):
        from ansible_know.server import _tool_error

        with caplog.at_level(logging.WARNING, logger="ansible_know"):
            result = _tool_error(
                OSError("/home/leaks/secret/cache missing"), "probe_tool",
            )

        # Client payload is sanitized and hinted.
        assert "/home/leaks" not in result["error"]
        assert "<path>" in result["error"]
        # The WARNING log line is sanitized too: local stdio clients can
        # see the server log, so unsanitized paths must not leak there.
        warning_lines = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and "probe_tool" in r.getMessage()
        ]
        assert warning_lines, "expected a WARNING log record"
        assert "/home/leaks" not in warning_lines[0].getMessage()

    def test_unexpected_failure_returns_sanitized_dict(self, caplog):
        from ansible_know.errors import maybe_add_hint
        from ansible_know.server import _tool_error
        from ansible_know.validation import sanitize_error

        with caplog.at_level(logging.ERROR, logger="ansible_know"):
            result = _tool_error(RuntimeError("defect"), "probe_tool")

        assert result == {"error": maybe_add_hint(sanitize_error("defect"), None)}
        assert any(
            r.levelno == logging.ERROR and "defect" in r.getMessage()
            for r in caplog.records
        )


class TestOpenWorldHints:
    """#261: openWorldHint=True on network-reaching tools, closed world otherwise."""

    # Tools that reach Galaxy, docs.redhat.com / docs.ansible.com, or shell
    # out to ansible-galaxy (directly or via fallback paths).
    EXPECTED_OPEN_WORLD = {
        "search_collections",
        "search_standalone_roles",
        "get_standalone_role_doc",
        "get_module_doc",
        "get_role_doc",
        "get_plugin_doc",
        "get_collection_docs",
        "search_docs",
        "fetch_doc",
        "ensure_collection",
        "generate_skill",
        "generate_role_skill",
        "generate_plugin_skill",
        "generate_collection_skills",
    }

    # Local-only tools: ansible-doc corpus, skill dirs, packaging, cache.
    EXPECTED_CLOSED_WORLD = {
        "search_modules",
        "search_plugins",
        "get_collection_manifest",
        "list_skills",
        "get_skill",
        "package_as_plugin",
        "package_for_lola",
        "clear_cache",
    }

    @pytest.mark.asyncio
    async def test_open_world_hint_pin(self):
        """tools/list must declare openWorldHint=True on exactly the
        network-reaching tools and openWorldHint=False on the local-only
        ones. The False must be EXPLICIT: MCP defaults openWorldHint to
        true when omitted (#261 review), so an unspecified value would
        leave local tools effectively open-world on the wire."""
        from fastmcp import Client

        from ansible_know.server import mcp

        async with Client(mcp) as client:
            tools = {t.name: t for t in await client.list_tools()}

        assert set(tools) == self.EXPECTED_OPEN_WORLD | self.EXPECTED_CLOSED_WORLD

        declared_open = {
            name
            for name, tool in tools.items()
            if tool.annotations is not None and tool.annotations.open_world_hint is True
        }
        assert declared_open == self.EXPECTED_OPEN_WORLD

        for name in self.EXPECTED_CLOSED_WORLD:
            annotations = tools[name].annotations
            assert annotations is not None, f"{name}: annotations missing"
            assert annotations.open_world_hint is False, (
                f"{name}: openWorldHint must be explicitly False — omitted "
                "serializes as the protocol default (true)"
            )

        # Wire format: camelCase `openWorldHint` must serialize explicitly
        # for every tool, matching its partition half.
        for name, tool in tools.items():
            serialized = tool.model_dump(by_alias=True, exclude_none=True)
            wire_value = serialized["annotations"]["openWorldHint"]
            assert wire_value is (name in self.EXPECTED_OPEN_WORLD), name
