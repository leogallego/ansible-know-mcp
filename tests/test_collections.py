"""Tests for ansible_know.collections."""

import json
import logging
import threading
from unittest.mock import MagicMock, patch

import pytest

from ansible_know.collections import CollectionManager, _extract_galaxy_error
from ansible_know.errors import CollectionInstallError


@pytest.fixture
def mgr():
    """Create a fresh CollectionManager for each test."""
    manager = CollectionManager()
    yield manager
    if manager._tmp_dir is not None:
        try:
            manager._tmp_dir.cleanup()
        except Exception:
            pass


def _make_subprocess_result(stdout="", stderr="", returncode=0):
    result = MagicMock()
    result.stdout = stdout
    result.stderr = stderr
    result.returncode = returncode
    return result


class TestGetCollectionsPath:
    def test_returns_none_before_install(self, mgr):
        assert mgr.get_collections_path() is None

    def test_returns_path_after_install(self, mgr):
        galaxy_stdout = "Installing 'netbox.netbox:4.1.0' to '<path>'\nnetbox.netbox:4.1.0 was installed successfully"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout)):
                mgr.ensure_collection("netbox.netbox")
        path = mgr.get_collections_path()
        assert path is not None
        assert "ansible_collections" not in path


class TestListInstalled:
    def test_returns_empty_before_install(self, mgr):
        assert mgr.list_installed() == {}

    def test_returns_installed_after_install(self, mgr):
        galaxy_stdout = "Installing 'netbox.netbox:4.1.0' to '<path>'\nnetbox.netbox:4.1.0 was installed successfully"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout)):
                mgr.ensure_collection("netbox.netbox")
        installed = mgr.list_installed()
        assert "netbox.netbox" in installed


class TestEnsureCollectionInstalls:
    def test_installs_collection(self, mgr):
        galaxy_stdout = "Installing 'netbox.netbox:4.1.0' to '<path>'\nnetbox.netbox:4.1.0 was installed successfully"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout)) as mock_run:
                result = mgr.ensure_collection("netbox.netbox")
        assert result["status"] == "installed"
        assert result["namespace"] == "netbox.netbox"
        assert result["version"] == "4.1.0"
        args = mock_run.call_args[0][0]
        assert "collection" in args
        assert "install" in args
        assert "netbox.netbox" in args

    def test_install_sets_ansible_local_tmp(self, mgr):
        galaxy_stdout = "Installing 'netbox.netbox:4.1.0' to '<path>'\nnetbox.netbox:4.1.0 was installed successfully"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout)) as mock_run:
                mgr.ensure_collection("netbox.netbox")
        env = mock_run.call_args[1]["env"]
        assert "ANSIBLE_LOCAL_TMP" in env

    def test_installs_with_version_pin(self, mgr):
        galaxy_stdout = "Installing 'netbox.netbox:3.9.0' to '<path>'\nnetbox.netbox:3.9.0 was installed successfully"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout)) as mock_run:
                result = mgr.ensure_collection("netbox.netbox", version="3.9.0")
        assert result["version"] == "3.9.0"
        args = mock_run.call_args[0][0]
        assert "netbox.netbox:==3.9.0" in args

    def test_no_version_skips_after_first_install(self, mgr):
        galaxy_stdout = "Installing 'netbox.netbox:4.0.0' to '<path>'\nnetbox.netbox:4.0.0 was installed successfully"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout)):
                mgr.ensure_collection("netbox.netbox")
            with patch("subprocess.run") as mock_run:
                result = mgr.ensure_collection("netbox.netbox")
        assert result["status"] == "already_installed"
        assert result["version"] == "4.0.0"
        mock_run.assert_not_called()

    def test_different_version_replaces(self, mgr):
        galaxy_stdout_1 = "Installing 'netbox.netbox:3.9.0' to '<path>'\nnetbox.netbox:3.9.0 was installed successfully"
        galaxy_stdout_2 = "Installing 'netbox.netbox:4.1.0' to '<path>'\nnetbox.netbox:4.1.0 was installed successfully"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout_1)):
                mgr.ensure_collection("netbox.netbox", version="3.9.0")
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout_2)):
                result = mgr.ensure_collection("netbox.netbox", version="4.1.0")
        assert result["status"] == "installed"
        assert "replacing" in result["message"].lower()
        assert "3.9.0" in result["message"]

    def test_skips_matching_pin(self, mgr):
        galaxy_stdout = "Installing 'netbox.netbox:3.9.0' to '<path>'\nnetbox.netbox:3.9.0 was installed successfully"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout)):
                mgr.ensure_collection("netbox.netbox", version="3.9.0")
            with patch("subprocess.run") as mock_run:
                result = mgr.ensure_collection("netbox.netbox", version="3.9.0")
        assert result["status"] == "already_installed"
        mock_run.assert_not_called()

    def test_passes_no_cache_flag(self, mgr):
        galaxy_stdout = "Installing 'netbox.netbox:4.1.0' to '<path>'\nnetbox.netbox:4.1.0 was installed successfully"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout)) as mock_run:
                mgr.ensure_collection("netbox.netbox")
        args = mock_run.call_args[0][0]
        assert "--no-cache" in args

    def test_reinstalls_different_version(self, mgr):
        galaxy_stdout_1 = "Installing 'netbox.netbox:3.9.0' to '<path>'\nnetbox.netbox:3.9.0 was installed successfully"
        galaxy_stdout_2 = "Installing 'netbox.netbox:4.0.0' to '<path>'\nnetbox.netbox:4.0.0 was installed successfully"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout_1)):
                mgr.ensure_collection("netbox.netbox", version="3.9.0")
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout_2)):
                result = mgr.ensure_collection("netbox.netbox", version="4.0.0")
        assert result["status"] == "installed"
        assert result["version"] == "4.0.0"
        assert mgr.list_installed()["netbox.netbox"] == "4.0.0"


class TestEnsureCollectionErrors:
    def test_galaxy_failure_raises(self, mgr):
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(
                stderr="ERROR! Failed to resolve collection netbox.netbox at /home/user/.ansible/tmp",
                returncode=1,
            )):
                with pytest.raises(CollectionInstallError, match="Failed to resolve"):
                    mgr.ensure_collection("netbox.netbox")

    def test_galaxy_failure_sanitizes_paths(self, mgr):
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(
                stderr="ERROR! at /home/user/.ansible/collections/path: denied",
                returncode=1,
            )):
                with pytest.raises(CollectionInstallError) as exc_info:
                    mgr.ensure_collection("netbox.netbox")
                assert "/home/user" not in str(exc_info.value)

    def test_timeout_raises(self, mgr):
        import subprocess as sp
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", side_effect=sp.TimeoutExpired(cmd="ansible-galaxy", timeout=120)):
                with pytest.raises(CollectionInstallError, match="timed out"):
                    mgr.ensure_collection("netbox.netbox")


class TestVersionParsing:
    def test_parses_version_from_stdout(self, mgr):
        galaxy_stdout = "Installing 'netbox.netbox:4.1.0' to '<path>'\nnetbox.netbox:4.1.0 was installed successfully"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout)):
                result = mgr.ensure_collection("netbox.netbox")
        assert result["version"] == "4.1.0"

    def test_fallback_to_manifest(self, mgr):
        galaxy_stdout = "Some unexpected output format"
        manifest_data = {"collection_info": {"version": "3.5.0"}}
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout)):
                import tempfile
                from pathlib import Path

                mgr._tmp_dir = tempfile.TemporaryDirectory()
                manifest_dir = Path(mgr._tmp_dir.name) / "ansible_collections" / "netbox" / "netbox"
                manifest_dir.mkdir(parents=True, exist_ok=True)
                (manifest_dir / "MANIFEST.json").write_text(json.dumps(manifest_data))
                result = mgr.ensure_collection("netbox.netbox")
        assert result["version"] == "3.5.0"

    def test_fallback_to_unknown(self, mgr):
        galaxy_stdout = "Some unexpected output format"
        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", return_value=_make_subprocess_result(stdout=galaxy_stdout)):
                result = mgr.ensure_collection("netbox.netbox")
        assert result["version"] == "unknown"


class TestConcurrentInstall:
    def test_same_collection_installs_once(self, mgr):
        call_count = 0
        def slow_run(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return _make_subprocess_result(
                stdout="Installing 'netbox.netbox:4.1.0' to '<path>'\nnetbox.netbox:4.1.0 was installed successfully"
            )

        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", side_effect=slow_run):
                t1 = threading.Thread(target=mgr.ensure_collection, args=("netbox.netbox",))
                t2 = threading.Thread(target=mgr.ensure_collection, args=("netbox.netbox",))
                t1.start()
                t2.start()
                t1.join()
                t2.join()
        assert call_count == 1  # second thread sees first's result and skips

    def test_different_collections_parallel(self, mgr):
        call_order = []
        def tracking_run(*args, **kwargs):
            cmd = args[0]
            ns = [a for a in cmd if "." in a and "ansible-galaxy" not in a][0]
            call_order.append(ns)
            return _make_subprocess_result(
                stdout=f"Installing '{ns}:1.0.0' to '<path>'\n{ns}:1.0.0 was installed successfully"
            )

        with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
            with patch("subprocess.run", side_effect=tracking_run):
                t1 = threading.Thread(target=mgr.ensure_collection, args=("netbox.netbox",))
                t2 = threading.Thread(target=mgr.ensure_collection, args=("community.general",))
                t1.start()
                t2.start()
                t1.join()
                t2.join()
        assert len(call_order) == 2
        assert set(call_order) == {"netbox.netbox", "community.general"}


class TestGalaxyErrorExtraction:
    """Regression tests for #278: actionable, sanitized ansible-galaxy errors."""

    # Exact stderr shape from the #278 repro (ensure_collection of a
    # namespace that cannot exist).
    REPRO_STDERR = (
        "[WARNING]: The specified collections path '/tmp/ansible_know_x8k2' "
        "appears to be part of the pip Ansible package. Managing these "
        "directly with ansible-galaxy could break the Ansible package. "
        "Install collections to a configured collections path, which will "
        "take precedence over collections found in the PYTHONPATH.\n"
        "[ERROR]: Failed to resolve the requested dependencies map. Could "
        "not satisfy the following requirements:\n"
        "* does.notexist:* (direct request)\n"
    )

    def test_leads_with_error_lines(self):
        message = _extract_galaxy_error(self.REPRO_STDERR)
        assert message.startswith(
            "Failed to resolve the requested dependencies map."
        )
        assert "does.notexist:* (direct request)" in message

    def test_drops_unrelated_warnings(self):
        message = _extract_galaxy_error(self.REPRO_STDERR)
        assert "[WARNING]" not in message
        assert "pip Ansible package" not in message

    def test_no_unresolved_path_placeholder(self):
        # The confusing literal '<path>' artifact must not appear in the
        # client-facing message (the WARNING line carrying it is dropped).
        message = _extract_galaxy_error(self.REPRO_STDERR)
        assert "<path>" not in message

    def test_redacts_paths_in_error_lines(self):
        stderr = (
            "[WARNING]: something unrelated\n"
            "[ERROR]: Could not find collection under /home/leaks/secret: denied\n"
        )
        message = _extract_galaxy_error(stderr)
        # Path redaction is preserved for the actionable error itself.
        assert "/home/leaks" not in message
        assert "<path>" in message

    def test_handles_error_bang_prefix(self):
        stderr = "ERROR! Failed to resolve collection netbox.netbox\n"
        message = _extract_galaxy_error(stderr)
        assert message == "Failed to resolve collection netbox.netbox"

    def test_error_bang_colon_variant_has_no_leading_colon(self):
        # ansible-galaxy occasionally emits "ERROR!: message"; the client
        # message must not carry the leftover separator colon.
        message = _extract_galaxy_error("ERROR!: weird resolution state\n")
        assert message == "weird resolution state"

    def test_fallback_drops_warnings_when_no_error_lines(self):
        stderr = (
            "[WARNING]: only noise\n"
            "ansible-galaxy: no collection found\n"
        )
        message = _extract_galaxy_error(stderr)
        assert "only noise" not in message
        assert "no collection found" in message

    def test_fallback_returns_original_when_only_warnings(self):
        stderr = "[WARNING]: nothing else here\n"
        message = _extract_galaxy_error(stderr)
        assert message == stderr.strip()

    def test_empty_stderr_falls_back_to_context(self):
        # ansible-galaxy may exit non-zero without writing to stderr; the
        # client-facing message must never be empty (review Finding 1).
        message = _extract_galaxy_error("")
        assert message
        assert "collection install" in message

    @pytest.mark.parametrize("stderr", ["", "\n", "   \n\t\n", "\n\n"])
    def test_blank_stderr_never_yields_empty_message(self, stderr):
        message = _extract_galaxy_error(stderr)
        assert message.strip()
        assert "failed with no error output" in message

    def test_ensure_collection_error_is_actionable(self, mgr, caplog):
        """Full #278 repro: ensure_collection raises a single-cause error."""
        with patch(
            "ansible_know.collections._find_ansible_galaxy",
            return_value="/usr/bin/ansible-galaxy",
        ):
            with patch(
                "subprocess.run",
                return_value=_make_subprocess_result(
                    stderr=self.REPRO_STDERR, returncode=1,
                ),
            ):
                with caplog.at_level(logging.WARNING, logger="ansible_know"):
                    with pytest.raises(CollectionInstallError) as exc_info:
                        mgr.ensure_collection("does.notexist")

        message = str(exc_info.value)
        assert "Failed to resolve the requested dependencies map." in message
        assert "does.notexist" in message
        assert "[WARNING]" not in message
        assert "<path>" not in message

    def test_full_stderr_still_logged(self, mgr, caplog):
        """Warnings are demoted to logs, not silently discarded."""
        with patch(
            "ansible_know.collections._find_ansible_galaxy",
            return_value="/usr/bin/ansible-galaxy",
        ):
            with patch(
                "subprocess.run",
                return_value=_make_subprocess_result(
                    stderr=self.REPRO_STDERR, returncode=1,
                ),
            ):
                with caplog.at_level(logging.WARNING, logger="ansible_know"):
                    with pytest.raises(CollectionInstallError):
                        mgr.ensure_collection("does.notexist")

        warning_records = [
            r for r in caplog.records if "does.notexist" in r.getMessage()
        ]
        assert warning_records, "full stderr must be logged for diagnosis"
        assert "pip Ansible package" in warning_records[0].getMessage()


class TestDrainAndCleanup:
    """Shutdown-safe cleanup: drain in-flight installs before deleting (#269)."""

    def test_rejects_installs_after_close(self, mgr):
        """After drain_and_cleanup, no install can start — a queued
        executor task must fail fast instead of recreating the temp dir."""
        mgr._get_or_create_tmpdir()
        mgr.drain_and_cleanup()
        with pytest.raises(CollectionInstallError, match="closed"):
            mgr._get_or_create_tmpdir()
        with pytest.raises(CollectionInstallError, match="shutting down"):
            mgr.ensure_collection("community.general")

    def test_drain_blocks_until_in_flight_install_releases_gate(self, mgr):
        """Deterministic handshake: while an installer holds the gate,
        drain_and_cleanup must block and the temp dir must stay intact;
        once the installer stops, the dir is deleted and the manager is
        closed."""
        import os

        tmp_path = mgr._get_or_create_tmpdir()
        entered = threading.Event()
        release = threading.Event()
        holder: dict = {}

        def blocked_run(*args, **kwargs):
            entered.set()
            release.wait(10)
            return _make_subprocess_result(returncode=1, stderr="boom")

        def run_install():
            with patch("ansible_know.collections._find_ansible_galaxy", return_value="/usr/bin/ansible-galaxy"):
                with patch("subprocess.run", side_effect=blocked_run):
                    try:
                        mgr.ensure_collection("netbox.netbox")
                    except Exception as exc:  # noqa: BLE001 — asserted below
                        holder["error"] = exc

        t = threading.Thread(target=run_install)
        t.start()
        assert entered.wait(10)

        drained = threading.Event()
        real_gate = mgr._install_gate
        reached_gate = threading.Event()

        class _RecordingGate:
            """Pins that the drain actually reached its gate acquisition —
            an unscheduled closer would otherwise also look 'alive'."""

            def __enter__(self):
                reached_gate.set()
                return real_gate.__enter__()

            def __exit__(self, *exc_info):
                return real_gate.__exit__(*exc_info)

        mgr._install_gate = _RecordingGate()

        def run_drain():
            mgr.drain_and_cleanup()
            drained.set()

        td = threading.Thread(target=run_drain)
        try:
            td.start()
            # While the installer holds the gate, drain cannot complete and
            # the temp dir must be intact (deterministic: gate held until
            # release).
            td.join(timeout=1.0)
            assert reached_gate.is_set(), "drain never reached its gate acquisition"
            assert td.is_alive(), "drain must block on the in-flight install"
            assert not drained.is_set()
            assert os.path.isdir(tmp_path), "temp dir must not be deleted mid-install"
        finally:
            release.set()
            t.join(10)
            td.join(10)
            assert not t.is_alive()
            assert not td.is_alive(), "drain should finish once the installer stops"
        assert drained.is_set()
        assert mgr._closed
        assert not os.path.isdir(tmp_path)
        assert isinstance(holder.get("error"), CollectionInstallError)

    def test_successful_install_tail_is_serialized_with_drain(self, mgr):
        """Regression (#269 re-review, Warning): the install tail — version
        parsing and cache publication — must be serialized with shutdown.
        A worker paused after its subprocess must not repopulate a closed
        manager, and a post-close call must not get a cached-success hit
        reporting a deleted collection as installed."""
        import os

        import ansible_know.collections as collections_module

        tmp_path = mgr._get_or_create_tmpdir()
        at_tail = threading.Event()
        release_tail = threading.Event()
        holder: dict = {}

        real_parse = collections_module._parse_version

        def slow_parse(*args, **kwargs):
            at_tail.set()  # subprocess done, gate still held, not yet published
            release_tail.wait(10)
            return real_parse(*args, **kwargs)

        def run_install():
            with patch(
                "ansible_know.collections._find_ansible_galaxy",
                return_value="/usr/bin/ansible-galaxy",
            ):
                with patch("subprocess.run", side_effect=lambda *a, **k: _make_subprocess_result(
                    stdout="Installing 'community.general:9.0.0' to '<path>'\n"
                    "community.general:9.0.0 was installed successfully"
                )):
                    with patch(
                        "ansible_know.collections._parse_version",
                        side_effect=slow_parse,
                    ):
                        try:
                            holder["result"] = mgr.ensure_collection("community.general")
                        except Exception as exc:  # noqa: BLE001 — asserted below
                            holder["error"] = exc

        t = threading.Thread(target=run_install)
        t.start()
        assert at_tail.wait(10), "installer never reached the parse/publish tail"

        drained = threading.Event()

        def run_drain():
            mgr.drain_and_cleanup()
            drained.set()

        try:
            td = threading.Thread(target=run_drain)
            td.start()
            # Deterministic: the tail holds the gate, so the drain cannot
            # complete (and cannot delete the dir or clear the cache).
            td.join(timeout=1.0)
            assert td.is_alive(), "drain must block on the unpublished install tail"
            assert not drained.is_set()
            assert os.path.isdir(tmp_path), "dir must not be deleted before publication"
        finally:
            release_tail.set()
            t.join(10)
            td.join(10)
            assert not t.is_alive()
            assert not td.is_alive()

        assert "error" not in holder, f"install failed: {holder.get('error')}"
        assert mgr._closed
        # Publication happened inside the gate, then drain's cleanup cleared
        # the cache — the closed manager must NOT report the collection.
        assert mgr._installed == {}
        assert not os.path.isdir(tmp_path)
        with pytest.raises(CollectionInstallError, match="shutting down"):
            mgr.ensure_collection("community.general")  # not cached-success

    def test_closed_check_precedes_cached_success(self, mgr):
        """The terminal check must precede the cached-success lookup: even a
        stale cache entry on a closed manager must not yield an
        'already_installed' success for a deleted collection (#269
        re-review)."""
        mgr.drain_and_cleanup()
        mgr._installed["community.general"] = "9.0.0"  # simulate stale cache
        with pytest.raises(CollectionInstallError, match="shutting down"):
            mgr.ensure_collection("community.general")

    def test_is_idempotent(self, mgr):
        mgr._get_or_create_tmpdir()
        mgr.drain_and_cleanup()
        mgr.drain_and_cleanup()  # second call: closed already set, cleanup no-op
        assert mgr._closed
        assert mgr._tmp_dir is None

    def test_plain_cleanup_keeps_manager_usable(self, mgr):
        """Deliberate scope: eviction paths (remove_session/TTL/LRU) keep
        using plain cleanup(), whose semantics are unchanged — only the
        shutdown path (drain_and_cleanup) closes the manager."""
        mgr._get_or_create_tmpdir()
        mgr.cleanup()
        assert not mgr._closed
        # A later tmpdir request still works (creates a fresh dir)
        assert mgr._get_or_create_tmpdir()
        mgr.cleanup()
