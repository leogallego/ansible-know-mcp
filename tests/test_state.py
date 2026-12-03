"""Tests for ansible_know.state."""

import asyncio
import time
from unittest.mock import MagicMock, patch

import pytest

from ansible_know.collections import CollectionManager
from ansible_know.errors import CollectionInstallError
from ansible_know.state import (
    DEFAULT_HANDLE,
    LifespanContext,
    ServerState,
    SessionManager,
    SharedState,
    is_valid_handle,
    mint_handle,
)


class TestServerState:
    def test_create_with_required_fields(self):
        mgr = CollectionManager()
        state = ServerState(collection_manager=mgr)
        assert state.collection_manager is mgr
        assert state.missing_collections == set()
        assert state.galaxy_servers == []
        assert state.upgrade_warned is False

    def test_clear_missing_namespace(self):
        mgr = CollectionManager()
        state = ServerState(collection_manager=mgr)
        state.missing_collections.add("netbox.netbox")
        state.clear_missing_namespace("netbox.netbox")
        assert "netbox.netbox" not in state.missing_collections

    def test_clear_missing_namespace_absent_is_noop(self):
        mgr = CollectionManager()
        state = ServerState(collection_manager=mgr)
        state.clear_missing_namespace("nonexistent.ns")
        assert state.missing_collections == set()

    def test_independent_instances(self):
        mgr1 = CollectionManager()
        mgr2 = CollectionManager()
        state1 = ServerState(collection_manager=mgr1)
        state2 = ServerState(collection_manager=mgr2)
        state1.missing_collections.add("netbox.netbox")
        assert "netbox.netbox" not in state2.missing_collections


class TestLifespanContext:
    def test_is_typed_dict(self):
        assert "http_client" in LifespanContext.__annotations__
        assert "shared" in LifespanContext.__annotations__
        assert "sessions" in LifespanContext.__annotations__

    def test_required_keys(self):
        assert "http_client" in LifespanContext.__required_keys__
        assert "shared" in LifespanContext.__required_keys__
        assert "sessions" in LifespanContext.__required_keys__


class TestSharedState:
    def test_default_fields(self):
        shared = SharedState()
        assert shared.galaxy_servers == []
        assert shared.version_info is None

    def test_with_values(self):
        servers = [MagicMock()]
        info = {"installed": "0.4.0", "latest": "0.5.0", "outdated": True}
        shared = SharedState(galaxy_servers=servers, version_info=info)
        assert shared.galaxy_servers is servers
        assert shared.version_info is info


class TestHandlePrimitives:
    def test_default_handle_is_stable_sentinel(self):
        assert DEFAULT_HANDLE == "default"

    def test_mint_handle_unique_hex(self):
        a, b = mint_handle(), mint_handle()
        assert a != b
        assert len(a) == 32 and all(c in "0123456789abcdef" for c in a)
        assert is_valid_handle(a)

    def test_is_valid_handle_rejects_garbage(self):
        assert is_valid_handle(DEFAULT_HANDLE)
        assert not is_valid_handle("../etc/passwd")
        assert not is_valid_handle("x" * 500)
        assert not is_valid_handle("not-hex-zzzz")
        assert not is_valid_handle("ABCDEF0123456789ABCDEF0123456789")  # uppercase not minted shape


class TestSessionManager:
    @pytest.mark.asyncio
    async def test_get_or_create_returns_same_for_same_id(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        state1 = await mgr.get_or_create("session-1")
        state2 = await mgr.get_or_create("session-1")
        assert state1 is state2

    @pytest.mark.asyncio
    async def test_get_or_create_returns_different_for_different_ids(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        state_a = await mgr.get_or_create("session-a")
        state_b = await mgr.get_or_create("session-b")
        assert state_a is not state_b

    @pytest.mark.asyncio
    async def test_session_state_has_shared_galaxy_servers(self):
        servers = [MagicMock()]
        shared = SharedState(galaxy_servers=servers)
        mgr = SessionManager(shared, collection_factory=CollectionManager)
        state = await mgr.get_or_create("session-1")
        assert state.galaxy_servers is servers

    @pytest.mark.asyncio
    async def test_on_version_update_updates_shared(self):
        shared = SharedState()
        mgr = SessionManager(shared, collection_factory=CollectionManager)
        await mgr.get_or_create("a")
        await mgr.get_or_create("b")

        new_info = {"installed": "0.4.0", "latest": "0.4.0", "outdated": False}
        await mgr.on_version_update(new_info)

        assert shared.version_info is new_info

    @pytest.mark.asyncio
    async def test_on_version_update_resets_upgrade_warned(self):
        shared = SharedState()
        mgr = SessionManager(shared, collection_factory=CollectionManager)
        state = await mgr.get_or_create("s1")
        state.upgrade_warned = True

        outdated_info = {"installed": "0.3.0", "latest": "0.4.0", "outdated": True}
        await mgr.on_version_update(outdated_info)

        assert state.upgrade_warned is False

    @pytest.mark.asyncio
    async def test_on_version_update_no_reset_when_not_outdated(self):
        shared = SharedState()
        mgr = SessionManager(shared, collection_factory=CollectionManager)
        state = await mgr.get_or_create("s1")
        state.upgrade_warned = True

        up_to_date = {"installed": "0.4.0", "latest": "0.4.0", "outdated": False}
        await mgr.on_version_update(up_to_date)

        assert state.upgrade_warned is True

    def test_all_installed_collections_empty(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        assert mgr.all_installed_collections == {}

    @pytest.mark.asyncio
    async def test_all_installed_collections_union(self):
        shared = SharedState()
        mgr = SessionManager(shared, collection_factory=CollectionManager)
        state_a = await mgr.get_or_create("a")
        state_b = await mgr.get_or_create("b")

        state_a.collection_manager.list_installed = MagicMock(
            return_value={"community.general": "9.0.0"},
        )
        state_b.collection_manager.list_installed = MagicMock(
            return_value={"ansible.posix": "1.6.0", "community.general": "9.1.0"},
        )

        result = mgr.all_installed_collections
        assert result["ansible.posix"] == "1.6.0"
        # Last-writer-wins: session "b" overwrites session "a" for duplicates
        assert result["community.general"] == "9.1.0"

    @pytest.mark.asyncio
    async def test_remove_session_calls_cleanup(self):
        shared = SharedState()
        mgr = SessionManager(shared, collection_factory=CollectionManager)
        state = await mgr.get_or_create("s1")
        state.collection_manager.cleanup = MagicMock()

        await mgr.remove_session("s1")

        state.collection_manager.cleanup.assert_called_once()
        # Second get_or_create should produce a new instance
        state2 = await mgr.get_or_create("s1")
        assert state2 is not state

    @pytest.mark.asyncio
    async def test_concurrent_get_or_create_same_id(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        results = await asyncio.gather(*[mgr.get_or_create("same") for _ in range(10)])
        assert all(r is results[0] for r in results)

    @pytest.mark.asyncio
    async def test_remove_session_nonexistent_is_noop(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        await mgr.remove_session("does-not-exist")

    @pytest.mark.asyncio
    async def test_close_all_cleans_every_session_and_clears_registry(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        state_a = await mgr.get_or_create("s-a")
        state_b = await mgr.get_or_create("s-b")
        state_a.collection_manager.cleanup = MagicMock()
        state_b.collection_manager.cleanup = MagicMock()

        count = await mgr.close_all()

        assert count == 2
        state_a.collection_manager.cleanup.assert_called_once()
        state_b.collection_manager.cleanup.assert_called_once()
        assert mgr.session_count == 0

    @pytest.mark.asyncio
    async def test_close_all_is_idempotent(self):
        """Second call is a no-op (#269: safe against double teardown)."""
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        await mgr.get_or_create("s1")
        assert await mgr.close_all() == 1
        assert await mgr.close_all() == 0
        assert mgr.session_count == 0

    @pytest.mark.asyncio
    async def test_close_all_isolates_per_session_failures(self):
        """One failing cleanup must not prevent the others (#269)."""
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        state_a = await mgr.get_or_create("s-a")
        state_b = await mgr.get_or_create("s-b")
        state_a.collection_manager.cleanup = MagicMock(
            side_effect=OSError("rmtree failed")
        )
        state_b.collection_manager.cleanup = MagicMock()

        count = await mgr.close_all()

        assert count == 2
        state_a.collection_manager.cleanup.assert_called_once()
        state_b.collection_manager.cleanup.assert_called_once()
        assert mgr.session_count == 0

    @pytest.mark.asyncio
    async def test_close_all_on_empty_manager_is_noop(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        assert await mgr.close_all() == 0

    @pytest.mark.asyncio
    async def test_close_all_after_remove_session_is_noop(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        await mgr.get_or_create("s1")
        await mgr.remove_session("s1")
        assert await mgr.close_all() == 0

    @pytest.mark.asyncio
    async def test_get_or_create_after_close_all_raises(self):
        """Terminal shutdown (#269 review): a session created after the
        drain would never be cleaned, so creation is rejected."""
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        await mgr.get_or_create("s1")
        await mgr.close_all()
        with pytest.raises(RuntimeError, match="closed"):
            await mgr.get_or_create("late")

    @pytest.mark.asyncio
    async def test_close_all_drains_in_flight_install_before_cleanup(self):
        """Regression (#269 review, Critical): an executor install running
        at shutdown keeps writing after its request coroutine is cancelled —
        close_all must wait for it to stop before deleting its temp dir,
        then reject further installs. Deterministic and network-free: the
        worker thread models the un-cancellable executor installer, holding
        the install gate exactly like the real subprocess window."""
        import os
        import threading

        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        state = await mgr.get_or_create("s1")
        cm = state.collection_manager
        tmp_path = cm._get_or_create_tmpdir()

        entered = threading.Event()
        release = threading.Event()

        def fake_install():
            # Same lock the real ensure_collection holds while its
            # ansible-galaxy subprocess writes into tmp_path.
            with cm._install_gate:
                entered.set()
                release.wait(10)

        installer = threading.Thread(target=fake_install)
        installer.start()
        assert entered.wait(10)

        close_result: dict[str, int] = {}
        closed = threading.Event()
        real_gate = cm._install_gate
        reached_gate = threading.Event()

        class _RecordingGate:
            """Pins that close_all actually reached its gate acquisition —
            an unscheduled closer would otherwise also look 'alive'."""

            def __enter__(self):
                reached_gate.set()
                return real_gate.__enter__()

            def __exit__(self, *exc_info):
                return real_gate.__exit__(*exc_info)

        cm._install_gate = _RecordingGate()

        def run_close():
            # Own event loop: models the lifespan teardown running while
            # the (already cancelled) request's executor work continues.
            close_result["count"] = asyncio.run(mgr.close_all())
            closed.set()

        closer = threading.Thread(target=run_close)
        try:
            closer.start()
            # While the installer holds the gate, close_all must still be
            # waiting — it cannot complete, and the temp dir must be intact.
            # Both assertions are deterministic: the gate is held until
            # release.set(), and correct close_all cannot reach cleanup
            # before acquiring it.
            closer.join(timeout=1.0)
            assert reached_gate.is_set(), "close_all never reached its gate acquisition"
            assert closer.is_alive(), "close_all must block on the in-flight install"
            assert not closed.is_set()
            assert os.path.isdir(tmp_path), "temp dir must not be deleted mid-install"
        finally:
            release.set()
            installer.join(10)
            closer.join(10)
            assert not installer.is_alive()
            assert not closer.is_alive(), "close_all should finish once the installer stops"
        assert closed.is_set()
        assert close_result["count"] == 1
        assert os.path.isdir(tmp_path) is False, (
            "temp dir must be deleted after the installer stopped writing"
        )
        assert cm._closed

        # Post-drain rejection (sync calls — no event loop needed):
        with pytest.raises(CollectionInstallError, match="closed"):
            cm._get_or_create_tmpdir()
        with pytest.raises(CollectionInstallError, match="shutting down"):
            cm.ensure_collection("community.general")

    @pytest.mark.asyncio
    async def test_close_all_cleanup_runs_outside_lock(self):
        """Session cleanup must not hold the session registry lock (#269):
        rmtree can block, and holding the asyncio lock would stall
        concurrent registry access during shutdown."""
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        state = await mgr.get_or_create("s1")
        original_cleanup = state.collection_manager.cleanup
        lock_states: list[bool] = []

        def spy_cleanup():
            lock_states.append(mgr._lock.locked())
            original_cleanup()

        state.collection_manager.cleanup = spy_cleanup
        await mgr.close_all()
        assert lock_states == [False]

    @pytest.mark.asyncio
    async def test_close_all_isolates_non_oserror_failures(self):
        """Any Exception (not just OSError) from one session's cleanup must
        not prevent the others (#269 review) — e.g. narrowing the except
        clause would be caught here."""
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        state_a = await mgr.get_or_create("s-a")
        state_b = await mgr.get_or_create("s-b")
        state_a.collection_manager.cleanup = MagicMock(
            side_effect=RuntimeError("unexpected")
        )
        state_b.collection_manager.cleanup = MagicMock()

        count = await mgr.close_all()

        assert count == 2
        state_b.collection_manager.cleanup.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_all_warning_includes_traceback(self, caplog):
        """The per-session isolation warning must carry exc_info so the
        failure is diagnosable from logs (#269 review)."""
        import logging

        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        state = await mgr.get_or_create("s1")
        state.collection_manager.cleanup = MagicMock(side_effect=OSError("rmtree failed"))

        # The emitting logger is the package-level 'ansible_know' — level
        # must be set on it, not on a child (#269 re-review).
        with caplog.at_level(logging.WARNING, logger="ansible_know"):
            await mgr.close_all()

        records = [r for r in caplog.records if "Session cleanup failed" in r.message]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert records[0].exc_info is not None
        assert records[0].exc_info[0] is OSError

    @pytest.mark.asyncio
    async def test_on_version_update_with_none(self):
        shared = SharedState(version_info={"installed": "0.3.0", "latest": "0.4.0", "outdated": True})
        mgr = SessionManager(shared, collection_factory=CollectionManager)
        state = await mgr.get_or_create("s1")
        state.upgrade_warned = True

        await mgr.on_version_update(None)

        assert shared.version_info is None
        assert state.upgrade_warned is True

    @pytest.mark.asyncio
    async def test_session_count_property(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        assert mgr.session_count == 0
        await mgr.get_or_create("a")
        assert mgr.session_count == 1
        await mgr.get_or_create("b")
        assert mgr.session_count == 2
        await mgr.remove_session("a")
        assert mgr.session_count == 1

    @pytest.mark.asyncio
    async def test_max_sessions_evicts_lru(self):
        mgr = SessionManager(
            SharedState(), collection_factory=CollectionManager,
            max_sessions=2,
        )
        state_a = await mgr.get_or_create("a")
        state_a.collection_manager.cleanup = MagicMock()
        await mgr.get_or_create("b")
        # Creating a third should evict "a" (LRU)
        await mgr.get_or_create("c")
        assert mgr.session_count == 2
        state_a.collection_manager.cleanup.assert_called_once()

    @pytest.mark.asyncio
    async def test_max_sessions_evicts_oldest_not_recent(self):
        mgr = SessionManager(
            SharedState(), collection_factory=CollectionManager,
            max_sessions=2,
        )
        state_a = await mgr.get_or_create("a")
        state_a.collection_manager.cleanup = MagicMock()
        state_b = await mgr.get_or_create("b")
        state_b.collection_manager.cleanup = MagicMock()
        # Touch "a" so "b" becomes LRU
        await mgr.get_or_create("a")
        await mgr.get_or_create("c")
        assert mgr.session_count == 2
        state_b.collection_manager.cleanup.assert_called_once()
        state_a.collection_manager.cleanup.assert_not_called()

    @pytest.mark.asyncio
    async def test_cleanup_stale_sessions_evicts_expired(self):
        mgr = SessionManager(
            SharedState(), collection_factory=CollectionManager,
            session_ttl=100,
        )
        state = await mgr.get_or_create("old")
        state.collection_manager.cleanup = MagicMock()

        # Simulate time passing beyond TTL
        mgr._last_accessed["old"] = time.monotonic() - 200

        evicted = await mgr.cleanup_stale_sessions()
        assert evicted == 1
        assert mgr.session_count == 0
        state.collection_manager.cleanup.assert_called_once()

    @pytest.mark.asyncio
    async def test_cleanup_stale_sessions_keeps_fresh(self):
        mgr = SessionManager(
            SharedState(), collection_factory=CollectionManager,
            session_ttl=3600,
        )
        await mgr.get_or_create("fresh")

        evicted = await mgr.cleanup_stale_sessions()
        assert evicted == 0
        assert mgr.session_count == 1

    @pytest.mark.asyncio
    async def test_cleanup_mixed_stale_and_fresh(self):
        mgr = SessionManager(
            SharedState(), collection_factory=CollectionManager,
            session_ttl=100,
        )
        state_old = await mgr.get_or_create("old")
        state_old.collection_manager.cleanup = MagicMock()
        await mgr.get_or_create("fresh")

        mgr._last_accessed["old"] = time.monotonic() - 200

        evicted = await mgr.cleanup_stale_sessions()
        assert evicted == 1
        assert mgr.session_count == 1

    @pytest.mark.asyncio
    async def test_remove_session_cleans_last_accessed(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        await mgr.get_or_create("s1")
        assert "s1" in mgr._last_accessed
        await mgr.remove_session("s1")
        assert "s1" not in mgr._last_accessed

    @pytest.mark.asyncio
    async def test_default_config_values(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        assert mgr.session_ttl == 4 * 3600
        assert mgr.max_sessions == 100

    @pytest.mark.asyncio
    async def test_env_var_overrides(self):
        with patch.dict("os.environ", {
            "ANSIBLE_KNOW_SESSION_TTL": "7200",
            "ANSIBLE_KNOW_MAX_SESSIONS": "50",
        }):
            mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
            assert mgr.session_ttl == 7200
            assert mgr.max_sessions == 50

    @pytest.mark.asyncio
    async def test_env_var_invalid_falls_back_to_default(self):
        with patch.dict("os.environ", {
            "ANSIBLE_KNOW_SESSION_TTL": "abc",
            "ANSIBLE_KNOW_MAX_SESSIONS": "not_a_number",
        }):
            mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
            assert mgr.session_ttl == 4 * 3600
            assert mgr.max_sessions == 100

    @pytest.mark.asyncio
    async def test_cleanup_stale_sessions_empty(self):
        mgr = SessionManager(
            SharedState(), collection_factory=CollectionManager,
            session_ttl=100,
        )
        evicted = await mgr.cleanup_stale_sessions()
        assert evicted == 0

    @pytest.mark.asyncio
    async def test_get_existing_returns_none_for_unminted_handle(self):
        # authenticity: a well-formed handle we never created must NOT be materialized
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        assert await mgr.get_existing(mint_handle()) is None
        assert mgr.session_count == 0  # no session created as a side effect

    @pytest.mark.asyncio
    async def test_get_existing_returns_state_after_create(self):
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        h = mint_handle()
        created = await mgr.get_or_create(h)
        assert await mgr.get_existing(h) is created

    @pytest.mark.asyncio
    async def test_get_or_create_still_creates_on_miss(self):
        # get_or_create remains the mint/default path and does create
        mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
        state = await mgr.get_or_create(mint_handle())
        assert state.missing_collections == set()

    @pytest.mark.asyncio
    async def test_env_var_minimum_clamp(self):
        with patch.dict("os.environ", {
            "ANSIBLE_KNOW_SESSION_TTL": "10",
            "ANSIBLE_KNOW_MAX_SESSIONS": "0",
        }):
            mgr = SessionManager(SharedState(), collection_factory=CollectionManager)
            assert mgr.session_ttl == 300
            assert mgr.max_sessions == 1
