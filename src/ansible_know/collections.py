"""Collection bootstrapping — temp-install collections for ansible-doc access.

Manages a process-lifetime temporary directory where collections are installed
via `ansible-galaxy collection install`. Thread-safe for concurrent installs.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from ansible_know.errors import CollectionInstallError
from ansible_know.types import EnsureCollectionResult
from ansible_know.validation import sanitize_error

__all__ = ["CollectionManager"]

logger = logging.getLogger("ansible_know")

_VERSION_PARSE_RE = re.compile(r"(\S+\.\S+):(\d+\.\d+\.\d+\S*)")


def _extract_galaxy_error(stderr: str, context: str = "collection install") -> str:
    """Extract the actionable error message from ansible-galaxy stderr.

    The client-facing message leads with the ``[ERROR]`` / ``ERROR!`` lines
    and their continuation lines (the actual failure cause); unrelated
    ``[WARNING]`` noise (e.g. the generic pip-package path warning emitted
    when installing with ``-p <tmpdir>``) is excluded here and demoted to
    the server log by the caller. Paths are redacted via ``sanitize_error``
    here so the result is safe to surface to clients, including for local
    calls.

    Falls back to the non-warning lines, then to the full sanitized stderr,
    and finally to a generic non-empty message carrying ``context`` — no
    failure ever produces an empty client-facing message (e.g. when
    ansible-galaxy exits non-zero without writing to stderr).
    """
    lines = stderr.splitlines()
    kept: list[str] = []
    capturing = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[WARNING]"):
            capturing = False
            continue
        if stripped.startswith("[ERROR]") or stripped.startswith("ERROR!"):
            capturing = True
            if stripped.startswith("[ERROR]"):
                stripped = stripped[len("[ERROR]"):].lstrip(":").strip() or stripped
            else:
                stripped = stripped[len("ERROR!"):].lstrip(":").strip() or stripped
            kept.append(stripped)
            continue
        if capturing:
            if not stripped:
                capturing = False  # blank line ends the error block
            else:
                kept.append(stripped)
    if not kept:
        kept = [
            line for line in lines if not line.strip().startswith("[WARNING]")
        ]
    message = sanitize_error("\n".join(kept).strip() or stderr.strip())
    return message or (
        f"ansible-galaxy {context} failed with no error output."
    )


def _find_ansible_galaxy() -> str:
    env_bin = Path(sys.executable).parent / "ansible-galaxy"
    if env_bin.exists():
        return str(env_bin)
    found = shutil.which("ansible-galaxy")
    if found:
        return found
    raise CollectionInstallError(
        "ansible-galaxy not found. Install ansible-core: pip install ansible-core"
    )


def _parse_version(stdout: str, collection_fqcn: str, tmpdir: str) -> str:
    for match in _VERSION_PARSE_RE.finditer(stdout):
        if match.group(1) == collection_fqcn:
            return match.group(2)

    parts = collection_fqcn.split(".")
    manifest_path = Path(tmpdir) / "ansible_collections" / parts[0] / parts[1] / "MANIFEST.json"
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text())
            version = manifest.get("collection_info", {}).get("version")
            if version:
                return version
        except json.JSONDecodeError:
            pass

    logger.warning("Could not parse installed version for %s", collection_fqcn)
    return "unknown"


class CollectionManager:
    """Manages temporary collection installation and tracking.

    Thread-safe manager for installing Ansible collections to a temporary
    directory and tracking their versions. Each instance maintains its own
    isolated state.
    """

    MAX_TRACKED_COLLECTIONS = 100

    def __init__(self) -> None:
        self._tmp_dir: tempfile.TemporaryDirectory | None = None
        self._installed: dict[str, str] = {}
        self._install_locks: dict[str, threading.Lock] = {}
        self._locks_lock = threading.Lock()
        self._install_gate = threading.Lock()  # serializes all ansible-galaxy subprocess calls
        self._closed = False  # set by drain_and_cleanup(): terminal, no further installs

    def _get_or_create_tmpdir(self) -> str:
        with self._locks_lock:
            if self._closed:
                raise CollectionInstallError(
                    "Collection manager is closed (server shutting down); "
                    "no further collection installs are possible."
                )
            if self._tmp_dir is None:
                self._tmp_dir = tempfile.TemporaryDirectory(prefix="ansible_know_")
            return self._tmp_dir.name

    def ensure_collection(self, collection_fqcn: str, version: str | None = None) -> EnsureCollectionResult:
        """Install a collection to the temp directory (thread-safe).

        Args:
            collection_fqcn: Two-part collection identifier (e.g., "netbox.netbox").
            version: Optional version constraint (e.g., "4.1.0").

        Installs once and pins the resolved version. Subsequent calls skip
        unless a different version is explicitly requested.

        Returns dict with keys: namespace, version, status, message.
        """
        with self._locks_lock:
            if len(self._install_locks) >= self.MAX_TRACKED_COLLECTIONS and collection_fqcn not in self._install_locks:
                raise CollectionInstallError(
                    f"Too many collections tracked ({self.MAX_TRACKED_COLLECTIONS}). "
                    "Restart the server to reset."
                )
            if collection_fqcn not in self._install_locks:
                self._install_locks[collection_fqcn] = threading.Lock()
            lock = self._install_locks[collection_fqcn]

        with lock:
            if self._closed:
                # Terminal shutdown (#269): even the cached-success fast path
                # below must not report an already-deleted collection as
                # installed after drain_and_cleanup().
                raise CollectionInstallError(
                    f"Server is shutting down; install of {collection_fqcn} aborted."
                )
            current = self._installed.get(collection_fqcn)
            if current and (not version or current == version):
                return {
                    "namespace": collection_fqcn,
                    "version": current,
                    "status": "already_installed",
                    "message": f"Collection {collection_fqcn} v{current} is already available.",
                }

            previous_version = current
            tmpdir = self._get_or_create_tmpdir()
            galaxy = _find_ansible_galaxy()

            collection_spec = f"{collection_fqcn}:=={version}" if version else collection_fqcn
            cmd = [galaxy, "collection", "install", collection_spec, "-p", tmpdir, "--force", "--no-cache"]

            env = os.environ.copy()
            env.setdefault("ANSIBLE_LOCAL_TMP", tempfile.gettempdir())

            with self._install_gate:
                if self._closed:
                    # Closed while this caller was queued on the gate (or on
                    # its per-FQCN lock): abort before running any subprocess.
                    # The tmpdir creation above was either rejected or will be
                    # (re)deleted by drain_and_cleanup's cleanup().
                    raise CollectionInstallError(
                        f"Server is shutting down; install of {collection_fqcn} aborted."
                    )
                try:
                    result = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        timeout=120,
                        env=env,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise CollectionInstallError(
                        f"ansible-galaxy timed out installing {collection_fqcn}"
                    ) from exc

                if result.returncode != 0:
                    # Demote ansible-galaxy WARNING noise to the log and lead
                    # the client-facing message with the actionable cause
                    # (#278). The full sanitized stderr is always logged; path
                    # redaction is preserved, including for local calls.
                    logger.warning(
                        "ansible-galaxy install failed for %s:\n%s",
                        collection_fqcn,
                        sanitize_error(result.stderr.strip()),
                    )
                    raise CollectionInstallError(
                        _extract_galaxy_error(
                            result.stderr,
                            context=f"install of {collection_fqcn} "
                            f"(exit code {result.returncode})",
                        )
                    )

                # Version parsing and cache publication stay INSIDE the gate
                # (#269 re-review): _parse_version reads files under tmpdir,
                # and the cache write must be serialized with shutdown —
                # otherwise drain_and_cleanup could delete the dir and clear
                # the cache between subprocess completion and publication,
                # and the late write would repopulate a closed manager.
                installed_version = _parse_version(result.stdout, collection_fqcn, tmpdir)
                self._installed[collection_fqcn] = installed_version

            if previous_version and previous_version != installed_version:
                message = (
                    f"Installed {collection_fqcn} v{installed_version}, "
                    f"replacing previously installed v{previous_version}."
                )
            elif version:
                message = f"Installed {collection_fqcn} v{installed_version}."
            else:
                message = f"Installed {collection_fqcn} v{installed_version} (latest)."

            return {
                "namespace": collection_fqcn,
                "version": installed_version,
                "status": "installed",
                "message": message,
            }

    def get_collections_path(self) -> str | None:
        with self._locks_lock:
            if self._tmp_dir is None:
                return None
            return self._tmp_dir.name

    def list_installed(self) -> dict[str, str]:
        with self._locks_lock:
            return dict(self._installed)

    def cleanup(self) -> None:
        """Remove the temporary directory and reset tracked state.

        Does **not** wait for in-flight installs: if an
        ``ansible-galaxy`` subprocess is running against this manager,
        deleting the directory here can race its writes (the pre-existing
        eviction-path behavior, kept deliberately for
        ``remove_session``/TTL/LRU). The shutdown path must use
        :meth:`drain_and_cleanup` instead.
        """
        with self._locks_lock:
            if self._tmp_dir is not None:
                self._tmp_dir.cleanup()
                self._tmp_dir = None
            self._installed.clear()
            self._install_locks.clear()

    def drain_and_cleanup(self) -> None:
        """Wait for any in-flight install to stop writing, then clean up.

        Shutdown-safe cleanup used by ``SessionManager.close_all()`` (#269).
        Plain ``cleanup()`` must never run while an ``ansible-galaxy``
        subprocess is still writing into the temp directory: the subprocess
        would recreate its ``-p`` target, leaving an untracked, unowned
        ``ansible_know_*`` directory behind (and the manager would no longer
        be registered anywhere to clean it).

        The handshake with installers is deterministic via ``_install_gate``,
        which covers the entire install tail — the ``subprocess.run`` window
        *plus* version parsing and cache publication:

        - an installer currently inside the gate finishes writing *and
          publishing its resolved version* before we acquire the gate and
          delete;
        - an installer queued on the gate (or on a per-FQCN lock) either
          acquires the gate *before* us — and thus finishes writing before
          our cleanup — or *after* us, sees ``_closed`` inside the gate, and
          aborts before running any subprocess;
        - a caller that has not yet reached ``_get_or_create_tmpdir()`` is
          rejected by the closed check there.

        This blocks the calling thread until any in-flight install completes
        (bounded by the 120s subprocess timeout). Acceptable on the shutdown
        path; eviction paths intentionally keep using plain ``cleanup()``.

        After this returns the manager is closed: ``ensure_collection`` and
        ``_get_or_create_tmpdir`` raise :class:`CollectionInstallError`, so
        no post-shutdown work can recreate the temp directory. Idempotent.

        Raises:
            OSError: If deleting the temp directory fails (from
                ``cleanup()``); propagates to the caller, which is
                expected to isolate per session (``close_all()`` does).
        """
        with self._locks_lock:
            self._closed = True
        with self._install_gate:
            self.cleanup()
