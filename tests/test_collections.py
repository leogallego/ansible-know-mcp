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
