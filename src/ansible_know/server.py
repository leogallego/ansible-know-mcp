"""Ansible Know MCP Server.

Provides 22 tools, 6 resources, and 5 prompts for module, role, and plugin discovery,
documentation search, Galaxy collection discovery, and skill generation
via the Model Context Protocol.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import warnings
from importlib.metadata import version as pkg_version
from typing import Annotated, Any

import httpx
from fastmcp import Context, FastMCP
from fastmcp.server.lifespan import lifespan
from fastmcp.tools import ToolResult
from mcp.types import ToolAnnotations

from ansible_know.async_utils import run_in_executor
from ansible_know.errors import (
    AnsibleDocError,
    AnsibleKnowError,
    InvalidHandleError,
    MissingHandleError,
    UnknownHandleError,
    ValidationError,
    collection_hint,
    maybe_add_hint,
)
from ansible_know.state import (
    DEFAULT_HANDLE,
    LifespanContext,
    ServerState,
    SessionManager,
    SharedState,
    is_valid_handle,
    mint_handle,
)
from ansible_know.types import (
    ClearCacheResult,
    CollectionDocsResult,
    CollectionSearchResult,
    EnsureCollectionResult,
    ErrorResponse,
    FetchDocResult,
    GenerateCollectionSkillsResult,
    GetModuleDocResult,
    GetPluginDocResult,
    GetRoleDocResult,
    GetStandaloneRoleDocResult,
    ManifestResult,
    ModuleMetadata,
    PackageAsPluginResult,
    PackageForLolaResult,
    PluginManifestInput,
    PluginMetadata,
    SearchDocsEntry,
    SkillEntry,
    StandaloneRoleSearchResult,
    VersionInfo,
)
from ansible_know.validation import (
    extract_collection_fqcn,
    sanitize_error,
    truncate_response,
    validate_doc_url,
    validate_fqcn,
    validate_install_path,
    validate_keyword,
    validate_lola_module_name,
    validate_mcp_server_url,
    validate_mcp_transport,
    validate_namespace,
    validate_plugin_name,
    validate_plugin_type,
    validate_query,
    validate_skill_name,
    validate_standalone_role_name,
    validate_tags,
    validate_version,
)

logger = logging.getLogger("ansible_know")

_VERSION = pkg_version("ansible-know-mcp")

_VERSION_CHECK_INTERVAL = 6 * 3600  # 6 hours

# Exceptions that represent *expected* tool failures: the errors.py domain
# hierarchy, OS/filesystem errors, and HTTP transport errors. Anything else
# reaching a handler's boundary catch is a programming defect and is logged
# with a full traceback (see _tool_error).
_EXPECTED_TOOL_ERRORS = (AnsibleKnowError, OSError, httpx.HTTPError)


def _tool_error(
    exc: Exception, tool: str, hint_namespace: str | None = None,
) -> dict[str, str]:
    """Classify one tool failure into the shared error-dict payload (#195).

    Expected failures — the ``errors.py`` hierarchy, OS/filesystem errors,
    and HTTP transport errors — log at WARNING with their (sanitized)
    message, so local stdio clients watching the server log do not see
    unsanitized paths. Anything else is a programming defect: it is logged
    at ERROR with the full traceback via ``logger.exception`` so tests and
    CI surface it, while the client still receives the same sanitized
    error-dict shape.

    The returned dict is flagged ``isError: true`` at the transport
    boundary by ``_flag_error_results``.
    """
    message = maybe_add_hint(sanitize_error(str(exc)), hint_namespace)
    if isinstance(exc, _EXPECTED_TOOL_ERRORS):
        logger.warning("%s failed: %s", tool, sanitize_error(str(exc)))
    else:
        logger.exception("%s failed unexpectedly: %s", tool, exc)
    return {"error": message}


def _flag_error_results(fn):
    """Flag error-dict tool returns with the MCP ``isError`` flag (#276).

    Tool handlers keep returning plain error dicts (the documented
    "tools return error dicts, not raise" contract). This registration-time
    wrapper converts any return dict carrying a top-level ``error: str``
    into a ``ToolResult`` with ``is_error=True`` at the transport boundary,
    so MCP clients can programmatically distinguish failure from success.
    The structured payload is preserved verbatim — including the
    ``doc_source: "unavailable"`` results that carry identifying context
    (module name, params) alongside the error.

    Returns without an ``error`` field — including documented partial
    successes such as ``generate_collection_skills`` (``succeeded``/``failed``
    counts) and multi-type ``search_plugins`` — pass through unflagged.
    """
    @functools.wraps(fn)
    async def _flagged(*args, **kwargs):
        result = await fn(*args, **kwargs)
        if isinstance(result, dict) and isinstance(result.get("error"), str):
            return ToolResult(
                content=result, structured_content=result, is_error=True,
            )
        return result
    return _flagged


def _mcp_tool(*args, **kwargs):
    """Register a tool whose error-dict returns are flagged ``isError`` (#276).

    The registered MCP tool wraps the handler with ``_flag_error_results``;
    the module-level function is returned unchanged so direct callers (and
    unit tests) keep seeing plain dicts.
    """
    def _register(fn):
        mcp.tool(*args, **kwargs)(_flag_error_results(fn))
        return fn
    return _register

# Module-level references for resource functions (no FastMCP Context).
_shared_state: SharedState | None = None
_session_manager: SessionManager | None = None


def _is_stable(v: str) -> bool:
    import re
    return bool(re.fullmatch(r"\d+(\.\d+)*", v.strip()))


def _parse_version(v: str) -> tuple[int, ...]:
    import re
    match = re.match(r"^(\d+(?:\.\d+)*)", v.strip())
    if not match:
        return (0,)
    return tuple(int(x) for x in match.group(1).split("."))


async def _check_pypi_version(client: httpx.AsyncClient) -> VersionInfo | None:
    if os.environ.get("ANSIBLE_KNOW_SKIP_UPDATE_CHECK", "").strip() in ("1", "true", "yes"):
        return None
    try:
        resp = await client.get(
            "https://pypi.org/pypi/ansible-know-mcp/json",
            timeout=httpx.Timeout(3.0),
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError):
        logger.debug("PyPI version check failed (non-blocking)")
        return None
    latest = data.get("info", {}).get("version", "")
    if not latest or not _is_stable(latest):
        return None
    outdated = _parse_version(latest) > _parse_version(_VERSION)
    return {
        "installed": _VERSION,
        "latest": latest,
        "outdated": outdated,
        "upgrade_command": "uvx --upgrade ansible-know-mcp",
    }


@lifespan
async def app_lifespan(server):
    global _shared_state, _session_manager
    from ansible_know.collections import CollectionManager
    from ansible_know.galaxy_config import load_galaxy_servers

    galaxy_servers = await run_in_executor(load_galaxy_servers)
    from ansible_know.config import USER_AGENT

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(10.0, read=120.0),
        verify=True,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        shared = SharedState(
            galaxy_servers=galaxy_servers,
        )
        sessions = SessionManager(shared, collection_factory=CollectionManager)
        _shared_state = shared
        _session_manager = sessions
        for gs in galaxy_servers:
            auth_type = "token" if gs.token else ("basic" if gs.username else "none")
            logger.info("Galaxy server: %s (%s, auth=%s)", gs.name, gs.url, auth_type)

        shared.version_info = await _check_pypi_version(client)
        check_task = asyncio.create_task(
            _periodic_version_check(client, shared, sessions)
        )
        cleanup_task = asyncio.create_task(
            _periodic_session_cleanup(sessions)
        )
        try:
            yield LifespanContext(
                http_client=client, shared=shared, sessions=sessions,
            )
        finally:
            check_task.cancel()
            cleanup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await check_task
            with contextlib.suppress(asyncio.CancelledError):
                await cleanup_task
            # Deterministic session cleanup at shutdown (#269): drop
            # every live session's temp dirs instead of leaving them
            # anchored by the module-global _session_manager for the
            # process lifetime. The try/finally preserves cancellation
            # propagation from the drain. (The former redhat_client
            # close here was removed with the nested MCP client, #301.)
            await sessions.close_all()

mcp = FastMCP(
    name="Ansible Know",
    version=_VERSION,
    instructions=(
        "Ansible module, role, and plugin discovery, documentation, and skill generation. "
        "Workflow: (1) search_collections to discover collections on Galaxy, "
        "(2) ensure_collection to install one for this session, "
        "(3) search_modules/search_plugins/get_collection_manifest to find content, "
        "(4) get_module_doc, get_role_doc, or get_plugin_doc for structured docs, "
        "(5) for standalone/legacy Galaxy roles, use search_standalone_roles then "
        "get_standalone_role_doc with a 2-part namespace.role identifier, "
        "(6) search_docs for conceptual guides with the matching source "
        "(ansible-core HOWTO, ansible-lint rules, aap-2.x product, "
        "cop-good-practices for CoP good practices / 'best practices' questions), "
        "then fetch_doc to retrieve full content "
        "(docs.redhat.com fetches use a public-HTML fallback when the deprecated "
        "nested MCP client is rejected with HTTP 401; for full fidelity connect "
        "the GA Red Hat Documentation MCP server https://docs-mcp.api.redhat.com/mcp "
        "directly in your client — that does not authenticate ansible-know's nested "
        "client), "
        "(7) generate_skill, generate_role_skill, or generate_plugin_skill for skill packages. "
        "Resources: server://version for version and upgrade status, "
        "galaxy://installed for session collections, "
        "docs://sources for configured doc sources, "
        "skills://list for generated skills."
    ),
    lifespan=app_lifespan,
)


def _galaxy_factory(ctx: Context | None = None):
    """Return a GalaxyClient factory that injects the shared semaphore."""
    from ansible_know.galaxy import GalaxyClient

    semaphore = None
    if ctx is not None:
        shared: SharedState = ctx.lifespan_context["shared"]
        semaphore = shared.enrichment_semaphore

    def _factory(config, http_client=None):
        return GalaxyClient.from_config(
            config, http_client=http_client,
            enrichment_semaphore=semaphore,
        )

    return _factory


def _galaxy_v1_factory(ctx: Context | None = None):
    from ansible_know.galaxy_v1 import GalaxyV1Client

    def _factory(config, http_client=None):
        return GalaxyV1Client.from_config(config, http_client=http_client)

    return _factory


def _is_local_request(ctx: Context | None = None) -> bool:
    """Return ``True`` only when this call is proven to be local (stdio / in-memory).

    Per-request, fail-closed transport detection. FastMCP's per-request
    accessor (``get_http_request``, identical signal in FM3 and FM4) raises
    ``RuntimeError("No active HTTP request found.")`` when there is no HTTP
    request in scope — that documented signal is the ONLY way this returns
    ``True``. Any HTTP request in scope, or any unexpected error, is treated
    as remote/untrusted (fail closed), because a false "local" positive
    would let a remote caller claim the shared default-workspace handle.
    """
    from fastmcp.server.dependencies import get_http_request

    try:
        get_http_request()
    except RuntimeError as exc:
        # Other RuntimeErrors may indicate dependency/middleware failures.
        return str(exc) == "No active HTTP request found."
    except Exception:
        return False  # ambiguous/unexpected => treat as remote (fail closed)
    return False  # a request is in scope => remote/HTTP


def _resolve_handle(
    ctx: Context | None, collection_handle: str | None, *, mint_if_missing: bool
) -> tuple[str, bool]:
    """Resolve a ``collection_handle`` to ``(handle, allow_create)``.

    Raises:
        InvalidHandleError: ``collection_handle`` is given but fails the
            format check (``is_valid_handle``).
        MissingHandleError: no ``collection_handle`` is given, the request
            cannot be proven local, and ``mint_if_missing`` is ``False``.

    Guarantee: an explicit ``collection_handle`` ALWAYS resolves via
    get-existing (``allow_create=False``), regardless of ``mint_if_missing``
    — including when the caller is ``ensure_collection`` re-presenting its
    own previously-minted handle. An unknown/expired explicit handle errors
    rather than being silently re-created; it must already exist, and it
    creates NO session. ``mint_if_missing`` only ever applies to the
    no-handle (``collection_handle is None``) branches below — it governs
    whether a *new* handle may be minted, never whether an *explicit* one
    may be materialized.

    The one exception to "explicit handle always resolves": ``DEFAULT_HANDLE``
    is the proven-local shared workspace, so an explicit ``DEFAULT_HANDLE`` on
    a request that cannot be proven local is rejected with ``MissingHandleError``
    (not resolved). This stops a remote caller from seizing the stdio/in-memory
    default workspace by passing the guessable ``"default"`` string in a
    mixed-transport process.
    """
    if collection_handle is not None:
        if not is_valid_handle(collection_handle):
            raise InvalidHandleError
        if collection_handle == DEFAULT_HANDLE and not _is_local_request(ctx):
            raise MissingHandleError  # default workspace is proven-local only
        return collection_handle, False
    if _is_local_request(ctx):
        return DEFAULT_HANDLE, True
    if mint_if_missing:
        return mint_handle(), True
    raise MissingHandleError


async def _get_state_and_handle(
    ctx: Context | None, collection_handle: str | None = None, *, mint_if_missing: bool = False
) -> tuple[ServerState, str]:
    """Resolve ``(ServerState, handle)`` for this call.

    Single resolution path shared by ``_get_state`` and callers that also
    need the resolved handle string (``ensure_collection``) — resolve/mint
    happens exactly once, avoiding a double-mint across two calls.

    Raises:
        InvalidHandleError: see ``_resolve_handle``.
        MissingHandleError: see ``_resolve_handle``.
        UnknownHandleError: an explicit, well-formed ``collection_handle``
            has no registered session (not allowed to be created). No
            session is created as a side effect.
    """
    if ctx is None:
        from ansible_know.collections import CollectionManager

        return ServerState(collection_manager=CollectionManager()), DEFAULT_HANDLE
    sessions: SessionManager = ctx.lifespan_context["sessions"]
    handle, allow_create = _resolve_handle(ctx, collection_handle, mint_if_missing=mint_if_missing)
    if allow_create:
        state = await sessions.get_or_create(handle)
    else:
        state = await sessions.get_existing(handle)
        if state is None:
            raise UnknownHandleError
    return state, handle


async def _get_state(
    ctx: Context | None, collection_handle: str | None = None, *, mint_if_missing: bool = False
) -> ServerState:
    """Return per-handle ``ServerState`` from ``ctx``, or an ephemeral one when ``ctx`` is ``None``.

    Raises:
        InvalidHandleError: see ``_resolve_handle``.
        MissingHandleError: see ``_resolve_handle``.
        UnknownHandleError: see ``_get_state_and_handle``.
    """
    state, _ = await _get_state_and_handle(ctx, collection_handle, mint_if_missing=mint_if_missing)
    return state


def _get_shared(ctx: Context | None) -> SharedState:
    """Return process-wide SharedState from ctx or module-level."""
    if ctx is not None:
        return ctx.lifespan_context["shared"]
    if _shared_state is not None:
        return _shared_state
    return SharedState()


def _get_http_client(ctx: Context | None) -> httpx.AsyncClient | None:
    """Extract http_client from the lifespan context."""
    if ctx is None:
        return None
    return ctx.lifespan_context["http_client"]


async def _maybe_warn_upgrade(ctx: Context | None, collection_handle: str | None = None) -> None:
    """Best-effort upgrade warning: never raises, never mints a handle.

    If the handle can't be resolved (missing/unknown/malformed), this
    silently skips the warning rather than surfacing a handle error to a
    caller that only wanted a courtesy notice. Any other unexpected error —
    whether from state resolution (e.g. temp-dir creation failing on the
    proven-local path) or from emission (a missing ``shared`` key, a
    malformed ``version_info``) — is also swallowed: the entire body runs
    best-effort, because the upgrade notice must never be the thing that
    fails a tool.
    """
    if ctx is None:
        return
    try:
        state = await _get_state(ctx, collection_handle)
        shared = _get_shared(ctx)
        version_info = shared.version_info
        if state.upgrade_warned or not version_info or not version_info.get("outdated"):
            return
        logger.warning(
            "ansible-know-mcp %s is outdated; latest is %s. Upgrade: %s",
            version_info["installed"], version_info["latest"], version_info["upgrade_command"],
        )
        state.upgrade_warned = True
    except (MissingHandleError, UnknownHandleError, InvalidHandleError):
        return
    except Exception:
        logger.debug("Upgrade-notice emission failed; skipping notice", exc_info=True)
        return


async def _periodic_session_cleanup(sessions: SessionManager) -> None:
    """Evict stale sessions periodically."""
    from ansible_know.state import SESSION_CLEANUP_INTERVAL

    while True:
        await asyncio.sleep(SESSION_CLEANUP_INTERVAL)
        try:
            await sessions.cleanup_stale_sessions()
        except Exception:
            logger.debug("Session cleanup raised unexpectedly", exc_info=True)


async def _periodic_version_check(
    client: httpx.AsyncClient,
    shared: SharedState,
    sessions: SessionManager,
) -> None:
    """Re-check PyPI for updates periodically (non-blocking)."""
    while True:
        await asyncio.sleep(_VERSION_CHECK_INTERVAL)
        if client.is_closed:
            return
        try:
            new_info = await _check_pypi_version(client)
        except Exception:
            logger.debug("Periodic version check raised unexpectedly", exc_info=True)
            continue
        if new_info is None:
            continue
        old_latest = (
            shared.version_info.get("latest")
            if shared.version_info
            else None
        )
        await sessions.on_version_update(new_info)
        if new_info.get("latest") != old_latest:
            logger.info(
                "Periodic version check: new version %s available",
                new_info.get("latest"),
            )


# --- Discovery tools (read-only) ---


@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=False))
async def search_modules(
    keyword: Annotated[
        str,
        "Search term (multi-word queries match entries containing every word, e.g. 'cisco vlan'). "
        "If you get no results, retry with fewer words.",
    ],
    namespace: Annotated[str | None, "Optional collection namespace filter (e.g. 'community.docker')"] = None,
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> dict[str, str] | ErrorResponse:
    """Find Ansible modules by keyword in name or description. Returns up to 50 matches as {fqcn: short_description}.

    Multi-word queries use AND semantics (every word must match somewhere
    in the name or description); results are ranked deterministically with
    stronger name matches first.

    Returns: {"module.fqcn": "short description", ...} or {"error": str} on failure.
    """
    logger.info("search_modules keyword=%r namespace=%r", keyword, namespace)
    try:
        validate_keyword(keyword)
        if namespace:
            validate_namespace(namespace)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import parser
        from ansible_know.config import SEARCH_MODULES_LIMIT

        state = await _get_state(ctx, collection_handle)
        results = await run_in_executor(
            parser.search_modules, keyword, collection_filter=namespace,
            collections_path=state.collection_manager.get_collections_path(),
        )
        if len(results) > SEARCH_MODULES_LIMIT:
            results = dict(list(results.items())[:SEARCH_MODULES_LIMIT])
        return results
    except Exception as exc:
        return _tool_error(exc, "search_modules", namespace)


@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=False))
async def search_plugins(
    keyword: Annotated[
        str,
        "Search term (multi-word queries match entries containing every word, e.g. 'netbox lookup'). "
        "If you get no results, retry with fewer words.",
    ],
    plugin_type: Annotated[
        str | None,
        "Plugin type filter (e.g. 'lookup', 'filter'). If omitted, searches all types.",
    ] = None,
    namespace: Annotated[str | None, "Optional collection namespace filter (e.g. 'netbox.netbox')"] = None,
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> dict[str, str] | ErrorResponse:
    """Find Ansible plugins by keyword. Returns up to 50 matches as {fqcn: short_description}.

    Multi-word queries use AND semantics (every word must match somewhere
    in the name or description), same as search_modules.

    Plugin types: lookup, filter, test, connection, become, strategy,
    callback, inventory, cache, cliconf, httpapi, netconf, shell, vars.
    On failure returns {"error": str}.
    """
    logger.info("search_plugins keyword=%r type=%r namespace=%r", keyword, plugin_type, namespace)
    try:
        validate_keyword(keyword)
        if namespace:
            validate_namespace(namespace)
        if plugin_type:
            validate_plugin_type(plugin_type)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import parser
        from ansible_know.config import PLUGIN_TYPES, SEARCH_MODULES_LIMIT

        state = await _get_state(ctx, collection_handle)
        cpath = state.collection_manager.get_collections_path()

        if plugin_type is not None:
            results = await run_in_executor(
                parser.search_plugins, keyword, plugin_type=plugin_type,
                collection_filter=namespace, collections_path=cpath,
            )
        else:
            # Parallelize across all 14 types
            async def _search_one_type(pt):
                try:
                    return await run_in_executor(
                        parser.search_plugins, keyword, plugin_type=pt,
                        collection_filter=namespace, collections_path=cpath,
                    )
                except (AnsibleDocError, OSError, ValidationError):
                    return None

            type_results = await asyncio.gather(
                *[_search_one_type(pt) for pt in PLUGIN_TYPES]
            )
            results = {}
            error_count = 0
            for r in type_results:
                if r is None:
                    error_count += 1
                else:
                    results.update(r)

            if not results and error_count == len(PLUGIN_TYPES):
                return {"error": "Plugin discovery failed for all plugin types. Check ansible-core installation."}

        if len(results) > SEARCH_MODULES_LIMIT:
            results = dict(list(results.items())[:SEARCH_MODULES_LIMIT])
        return results
    except Exception as exc:
        return _tool_error(exc, "search_plugins", namespace)


@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=True))
async def get_module_doc(
    module_name: Annotated[str, "Fully-qualified collection name (e.g. 'ansible.builtin.copy')"],
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> GetModuleDocResult | ErrorResponse:
    """Get full structured documentation for one module.

    Returns: module_name, short_description, params (list with name/type/required/default/choices/description/aliases),
    examples (raw YAML), is_api_module, doc_source ('local' or 'galaxy').
    When doc_source is 'galaxy', also includes doc_version and optionally doc_warning.
    Falls back to Galaxy if collection is not installed locally.
    On failure returns {"error": str}.
    """
    logger.info("get_module_doc module=%r", module_name)
    await _maybe_warn_upgrade(ctx, collection_handle)
    try:
        validate_fqcn(module_name)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import resolution

        state = await _get_state(ctx, collection_handle)
        http_client = _get_http_client(ctx)
        result = await resolution.resolve_module_doc(
            module_name, http_client=http_client, galaxy_servers=state.galaxy_servers,
            client_factory=_galaxy_factory(ctx),
            missing_collections=state.missing_collections,
            collections_path=state.collection_manager.get_collections_path(),
        )
        if "error" in result:
            ns = extract_collection_fqcn(module_name)
            result["error"] = maybe_add_hint(result["error"], ns)
        return result
    except Exception as exc:
        return _tool_error(exc, "get_module_doc", extract_collection_fqcn(module_name))


@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=True))
async def get_role_doc(
    role_name: Annotated[str, "Fully-qualified role name (e.g. 'fedora.linux_system_roles.timesync')"],
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> GetRoleDocResult | ErrorResponse:
    """Get full structured documentation for one role.

    Returns: role_name, content_type ('role'), short_description,
    doc_source ('local', 'galaxy_readme', or 'unavailable'),
    entry_points (dict of entry point names to {description, options}),
    dependencies (list), examples (str).
    When doc_source is 'galaxy_readme', also includes doc_version and doc_warning.
    Falls back to Galaxy README parsing if local ansible-doc returns empty.
    On validation failure returns {"error": str}.
    """
    logger.info("get_role_doc role=%r", role_name)
    await _maybe_warn_upgrade(ctx, collection_handle)
    try:
        validate_fqcn(role_name)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import resolution

        state = await _get_state(ctx, collection_handle)
        http_client = _get_http_client(ctx)
        return await resolution.resolve_role_doc(
            role_name, http_client=http_client, galaxy_servers=state.galaxy_servers,
            client_factory=_galaxy_factory(ctx),
            missing_collections=state.missing_collections,
            collections_path=state.collection_manager.get_collections_path(),
        )
    except Exception as exc:
        return _tool_error(exc, "get_role_doc", extract_collection_fqcn(role_name))


# Discovery tool: reads only the shared galaxy_servers config (no per-client state),
# so it deliberately takes NO collection_handle and works on remote without one —
# lets clients discover collections before installing. The collection-touching tools
# DO require a handle for per-client isolation (see _resolve_handle).
@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=True))
async def get_standalone_role_doc(
    role_name: Annotated[
        str,
        "Standalone role identifier from search_standalone_roles (namespace.role).",
    ],
    ctx: Context | None = None,
) -> GetStandaloneRoleDocResult | ErrorResponse:
    """Get standalone role documentation for a 2-part namespace.role identifier.

    Use this for standalone roles discovered with search_standalone_roles.
    This tool does not replace get_role_doc for collection roles.
    """
    logger.info("get_standalone_role_doc role=%r", role_name)
    await _maybe_warn_upgrade(ctx)
    try:
        validate_standalone_role_name(role_name)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import resolution

        galaxy_servers = _get_shared(ctx).galaxy_servers
        http_client = _get_http_client(ctx)
        return await resolution.resolve_standalone_role_doc(
            role_name,
            v1_client_factory=_galaxy_v1_factory(ctx),
            http_client=http_client,
            galaxy_servers=galaxy_servers,
        )
    except Exception as exc:
        return _tool_error(exc, "get_standalone_role_doc")


@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=True))
async def get_plugin_doc(
    plugin_name: Annotated[str, "Fully-qualified plugin name (e.g. 'netbox.netbox.nb_lookup')"],
    plugin_type: Annotated[
        str,
        "Plugin type (lookup, filter, test, connection, become, "
        "strategy, callback, inventory, cache, cliconf, httpapi, "
        "netconf, shell, or vars)",
    ],
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> GetPluginDocResult | ErrorResponse:
    """Get full structured documentation for one plugin.

    Returns: plugin_name, plugin_type, short_description, params, examples,
    doc_source ('local' or 'galaxy').
    Falls back to Galaxy if collection is not installed locally.
    On failure returns {"error": str}.
    """
    logger.info("get_plugin_doc plugin=%r type=%r", plugin_name, plugin_type)
    await _maybe_warn_upgrade(ctx, collection_handle)
    try:
        validate_fqcn(plugin_name)
        validate_plugin_type(plugin_type)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import resolution

        state = await _get_state(ctx, collection_handle)
        http_client = _get_http_client(ctx)
        return await resolution.resolve_plugin_doc(
            plugin_name, plugin_type,
            http_client=http_client, galaxy_servers=state.galaxy_servers,
            client_factory=_galaxy_factory(ctx),
            missing_collections=state.missing_collections,
            collections_path=state.collection_manager.get_collections_path(),
        )
    except Exception as exc:
        return _tool_error(exc, "get_plugin_doc", extract_collection_fqcn(plugin_name))


@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=True))
async def search_docs(
    query: Annotated[str, "Search term to match against documentation titles, summaries, and topics"],
    source: Annotated[
        str | None,
        "Filter to a single source (e.g. 'cop-good-practices', 'ansible-core', 'aap-2.6'). "
        "Good-practices / 'best practices' / GPA questions use source='cop-good-practices'.",
    ] = None,
    topic: Annotated[str | None, "Filter by topic tag"] = None,
    audience: Annotated[str | None, "Filter by audience tag"] = None,
    core_only: Annotated[bool, "If true, only return entries marked as core"] = False,
    ctx: Context | None = None,
) -> list[SearchDocsEntry] | ErrorResponse:
    """Search documentation manifests for conceptual guides.

    Returns up to 20 matching entries with title, summary, topic, audience, lines, source, and raw URL.
    On failure returns {"error": str}.

    Multi-word queries first match entries containing every word (AND);
    if nothing matches exactly, a relaxed pass returns ranked partial
    matches (ranked by how many words hit the title, summary, and
    topics) instead of returning empty (#291).

    Choose ``source`` by corpus:
    - ansible-core (or omit): official HOWTO — playbooks, vault, inventory syntax
    - ansible-lint: rules and profiles
    - ansible-navigator / ansible-builder / ansible-creator / molecule: matching source
    - aap-2.5 / aap-2.6 / aap-2.7: AAP product manuals
    - cop-good-practices: CoP opinionated practices (role design, naming, CaC, Git,
      testing process). Users often say "best practices"; do not invent cop-best-practices.
    Unfiltered search fills the 20-hit window with official + AAP first; CoP may be
    absent — retry with source='cop-good-practices' for CoP-shaped questions.
    """
    logger.info("search_docs query=%r", query)
    try:
        validate_query(query)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import docs

        return await docs.search_docs(
            query=query, source=source, topic=topic, audience=audience,
            core_only=core_only, http_client=_get_http_client(ctx),
        )
    except Exception as exc:
        return _tool_error(exc, "search_docs")


@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=True))
async def fetch_doc(
    url: Annotated[
        str,
        "A docs.ansible.com, docs.redhat.com, or CoP raw GitHub README.adoc URL "
        "from search_docs hits, to fetch as markdown",
    ],
    max_tokens: Annotated[
        int | None,
        "If set, return error instead of content when the page exceeds this token count. "
        "docs.ansible.com uses the x-markdown-tokens response header; CoP and "
        "Embed estimate tokens from the fetched body.",
    ] = None,
    ctx: Context | None = None,
) -> FetchDocResult | ErrorResponse:
    """Fetch a docs page as clean Markdown.

    Returns documentation content ready for LLM consumption.
    Use search_docs to discover relevant page URLs. Accepts docs.ansible.com,
    docs.redhat.com, or CoP good-practices raw GitHub README.adoc URLs from
    search_docs hits (not arbitrary raw.githubusercontent.com hosts).

    docs.redhat.com URLs are fetched over unauthenticated public HTTP
    (HTML → markdown, soft-404 detection, /html/ rewriting). When public
    retrieval fails (bot protection, HTTP errors, not-found pages), the
    error explains how to connect the GA Red Hat Documentation MCP server
    (https://docs-mcp.api.redhat.com/mcp) directly in your AI client.
    `search_docs` with the aap-2.5/aap-2.6/aap-2.7 sources uses
    shipped local manifests and is unaffected.
    """
    logger.info("fetch_doc url=%r max_tokens=%r", url, max_tokens)
    try:
        validate_doc_url(url)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from urllib.parse import urlparse as _urlparse
        parsed = _urlparse(url)

        if parsed.netloc == "docs.redhat.com":
            from ansible_know.redhat_docs import fetch_redhat_doc
            return await fetch_redhat_doc(
                url=url, max_tokens=max_tokens,
                http_client=_get_http_client(ctx),
            )
        if parsed.netloc == "raw.githubusercontent.com":
            from ansible_know import docs
            return await docs.fetch_cop_content(
                url=url, max_tokens=max_tokens, http_client=_get_http_client(ctx),
            )
        from ansible_know import docs
        return await docs.fetch_doc_content(
            url=url, max_tokens=max_tokens, http_client=_get_http_client(ctx),
        )
    except Exception as exc:
        return _tool_error(exc, "fetch_doc")


# Discovery tool: no collection_handle — reads only shared galaxy_servers config,
# works on remote without one (see get_standalone_role_doc for the full rationale).
@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=True))
async def search_collections(
    query: Annotated[str, "Search keyword (e.g., 'netbox', 'cisco ios', 'vmware')"],
    tags: Annotated[str | None, "Optional comma-separated Galaxy tags to filter (e.g., 'networking,cloud')"] = None,
    ctx: Context | None = None,
) -> CollectionSearchResult | ErrorResponse:
    """Search Ansible Galaxy for collections by keyword.

    Returns non-deprecated collections ranked by download count.
    Use this to discover which collection provides modules for a
    specific platform or use case.

    After finding a collection, use ensure_collection() to install it,
    then get_module_doc() or get_collection_manifest() to explore its modules.

    Returns: {"query": str, "count": int, "collections": [{"namespace": str,
    "description": str, "tags": [str], "latest_version": str, "module_count": int,
    "download_count": int, "deprecated": bool, "signed": bool}, ...]}
    On failure returns {"error": str}.
    """
    logger.info("search_collections query=%r tags=%r", query, tags)
    await _maybe_warn_upgrade(ctx)
    try:
        validate_query(query)
        if tags:
            validate_tags(tags)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import resolution

        galaxy_servers = _get_shared(ctx).galaxy_servers
        http_client = _get_http_client(ctx)
        return await resolution.search_galaxy_collections(
            query, tags=tags, http_client=http_client, galaxy_servers=galaxy_servers,
            client_factory=_galaxy_factory(ctx),
        )
    except Exception as exc:
        return _tool_error(exc, "search_collections")


# Discovery tool: no collection_handle — reads only shared galaxy_servers config,
# works on remote without one (see get_standalone_role_doc for the full rationale).
@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=True))
async def search_standalone_roles(
    query: Annotated[str, "Search keyword for Galaxy standalone/legacy roles (keywords search)"],
    tags: Annotated[
        str | None,
        "Optional Galaxy tag filter. If comma-separated, only the first tag segment is used.",
    ] = None,
    ctx: Context | None = None,
) -> StandaloneRoleSearchResult | ErrorResponse:
    """Search Galaxy standalone/legacy roles by keyword.

    This targets standalone (2-part) roles. Collection roles use
    search_collections/get_role_doc. tags accepts a single Galaxy tag; if
    comma-separated values are provided, only the first segment is sent.

    If public Galaxy is disabled and no configured server supports v1 role
    endpoints, expect a v1-unsupported error.
    """
    logger.info("search_standalone_roles query=%r tags=%r", query, tags)
    await _maybe_warn_upgrade(ctx)
    try:
        validate_query(query)
        if tags:
            validate_tags(tags)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import resolution

        galaxy_servers = _get_shared(ctx).galaxy_servers
        http_client = _get_http_client(ctx)
        # Spec §7.1: tool boundary sends only first tag segment.
        # GalaxyV1Client._first_tag is defense-in-depth.
        v1_tags = tags.split(",", 1)[0].strip() if tags else None
        return await resolution.search_standalone_roles(
            query,
            tags=v1_tags,
            v1_client_factory=_galaxy_v1_factory(ctx),
            http_client=http_client,
            galaxy_servers=galaxy_servers,
        )
    except Exception as exc:
        return _tool_error(exc, "search_standalone_roles")


@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=False))
async def get_collection_manifest(
    collection_namespace: Annotated[str, "Collection namespace (e.g. 'netbox.netbox')"],
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> ManifestResult | ErrorResponse:
    """Get a lightweight collection overview: module/role/plugin names with one-line descriptions.

    Prefer this over get_collection_docs when exploring a collection — it
    returns a compact summary suitable for deciding which modules to drill
    into with get_module_doc.

    Computes a fresh overview without reading or writing project MANIFEST.json
    files (metadata extraction only, no skill generation or cache persistence).
    Explicit skill-generation tools still persist their own manifests.
    On failure returns {"error": str}.

    Module docs are fetched in batched ansible-doc calls. If the entire batch
    fails hard, the overview contains zero module entries (roles/plugins
    from list discovery are still included when present).
    """
    logger.info("get_collection_manifest namespace=%r", collection_namespace)
    try:
        validate_namespace(collection_namespace)
    except ValidationError as exc:
        return {"error": str(exc)}

    await _maybe_warn_upgrade(ctx, collection_handle)
    try:
        from ansible_know import collection_manifest, parser, resolution

        state = await _get_state(ctx, collection_handle)
        installed_version = state.collection_manager.list_installed().get(collection_namespace)
        cpath = state.collection_manager.get_collections_path()

        modules = await run_in_executor(
            parser.search_modules, "", collection_filter=collection_namespace,
            collections_path=cpath,
        )

        roles_raw = {}
        try:
            roles_raw = await run_in_executor(
                parser.list_roles, collection_filter=collection_namespace,
                collections_path=cpath,
            )
        except (AnsibleDocError, OSError) as exc:
            logger.warning("list_roles failed for %s: %s", collection_namespace, exc)

        plugin_results = await resolution.discover_collection_plugins(
            collection_namespace, collections_path=cpath,
        )
        plugins_raw: dict[str, dict[str, str]] = {}
        for ptype, type_plugins in plugin_results:
            for pfqcn, pdesc in type_plugins.items():
                plugins_raw[pfqcn] = {"description": pdesc, "plugin_type": ptype}

        if not modules and not roles_raw and not plugins_raw:
            return {"error": (
                f"No modules, roles, or plugins found in collection '{collection_namespace}'."
                + collection_hint(collection_namespace)
            )}

        # One (chunked) ansible-doc call instead of N per-module subprocesses.
        try:
            module_metadata_by_fqcn = await run_in_executor(
                parser.load_module_metadata_batch,
                sorted(modules),
                collections_path=cpath,
            )
        except AnsibleDocError as exc:
            logger.warning(
                "Batch module doc fetch failed for %s: %s",
                collection_namespace, exc,
            )
            module_metadata_by_fqcn = {}
        metadata_list = list(module_metadata_by_fqcn.values())

        roles_metadata = []
        for role_fqcn, role_data in sorted(roles_raw.items()):
            entry_points = list(role_data.get("entry_points", {}).keys()) or ["main"]
            has_specs = bool(role_data.get("entry_points", {}))
            roles_metadata.append({
                "fqcn": role_fqcn,
                "description": role_data.get("description", ""),
                "has_argument_specs": has_specs,
                "entry_points": entry_points,
            })

        plugins_metadata = []
        for pfqcn, pinfo in sorted(plugins_raw.items()):
            plugins_metadata.append({
                "fqcn": pfqcn,
                "plugin_type": pinfo["plugin_type"],
                "description": pinfo["description"],
                "param_count": 0,
            })

        manifest = await run_in_executor(
            collection_manifest.generate_manifest,
            collection_namespace, metadata_list,
            roles_metadata=roles_metadata,
            plugins_metadata=plugins_metadata,
            collection_version=installed_version,
        )
        return manifest
    except Exception as exc:
        return _tool_error(exc, "get_collection_manifest", collection_namespace)


@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=True))
async def get_collection_docs(
    collection_namespace: Annotated[str, "Collection namespace (e.g. 'netbox.netbox')"],
    version: Annotated[str | None, "Optional version (e.g. '3.23.0'). If omitted, uses latest."] = None,
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> CollectionDocsResult | ErrorResponse:
    """Get full parameter-level documentation for every module in a collection from Galaxy.

    WARNING: output can be very large (100 KB+) for collections with many modules.
    Use get_collection_manifest first for a compact overview, then get_module_doc
    for the specific modules you need.  Reserve this tool for batch operations
    that genuinely need all parameter details at once (e.g. skill generation).

    Returns all module docs in a single API call without installing the collection.
    Result shape: {"modules": {fqcn: {module_name, short_description, params, examples, is_api_module}, ...},
    "doc_source": "galaxy", "doc_version": str}.
    On failure returns {"error": str}.
    """
    logger.info("get_collection_docs namespace=%r version=%r", collection_namespace, version)
    await _maybe_warn_upgrade(ctx, collection_handle)
    try:
        validate_namespace(collection_namespace)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import resolution

        state = await _get_state(ctx, collection_handle)
        http_client = _get_http_client(ctx)
        return await resolution.resolve_collection_module_docs(
            collection_namespace,
            version=version,
            http_client=http_client,
            galaxy_servers=state.galaxy_servers,
            client_factory=_galaxy_factory(ctx),
        )
    except Exception as exc:
        return _tool_error(exc, "get_collection_docs", collection_namespace)


@_mcp_tool(
    annotations=ToolAnnotations(
        idempotentHint=True, readOnlyHint=False, destructiveHint=False, open_world_hint=True
    )
)
async def ensure_collection(
    collection_namespace: Annotated[str, "Collection namespace (e.g. 'netbox.netbox')"],
    version: Annotated[
        str | None,
        "Optional version (e.g. '4.1.0'). If omitted, installs latest and pins the resolved version.",
    ] = None,
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> EnsureCollectionResult | ErrorResponse:
    """Install a collection to a temporary directory for this session.

    Installs once and pins the resolved version. Subsequent calls with the
    same namespace skip unless a different version is explicitly requested.
    If a different version is requested than currently installed, the
    collection will be reinstalled.

    Returns dict with keys:
    - namespace: str — the collection namespace
    - version: str — the installed/active version (always set)
    - status: 'installed' (freshly installed or upgraded) or
      'already_installed' (same version already present, no action taken)
    - message: str — human-readable summary including the active version
    - handle: str — opaque session handle; pass it as collection_handle to
      subsequent tool calls on remote connections
    On failure returns {"error": str}.

    Pass collection_handle when re-invoking ensure_collection on a remote
    connection with a handle obtained from a prior call (e.g. to install an
    additional collection into the same session). Omit it on local stdio, or
    on remote when you want a brand-new session handle minted.
    """
    logger.info("ensure_collection namespace=%r version=%r", collection_namespace, version)
    await _maybe_warn_upgrade(ctx, collection_handle)
    try:
        validate_namespace(collection_namespace)
        if version:
            validate_version(version)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        state, handle = await _get_state_and_handle(ctx, collection_handle, mint_if_missing=True)
        result = await run_in_executor(
            state.collection_manager.ensure_collection, collection_fqcn=collection_namespace, version=version,
        )
        state.clear_missing_namespace(collection_namespace)
        result["handle"] = handle
        logger.info(
            "ensure_collection result: namespace=%s version=%s status=%s",
            result["namespace"], result["version"], result["status"],
        )
        return result
    except Exception as exc:
        return _tool_error(exc, "ensure_collection")


# --- Skill management tools ---


@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=False))
async def list_skills(
    collection: Annotated[
        str | None,
        "Optional collection namespace to filter skills (e.g. 'netbox.netbox'). "
        "Without this, returns all skills.",
    ] = None,
) -> list[SkillEntry] | ErrorResponse:
    """List all available generated skills. Returns name, description, path for each.

    Searches ``ANSIBLE_KNOW_SKILLS_PATH`` (colon-separated) when set, otherwise
    the single ``SKILLS_DIR``. Duplicate names keep the first path's entry.

    Returns: [{"name": str, "description": str, "path": str}, ...] or {"error": str} on failure.
    """
    logger.info("list_skills collection=%r", collection)
    if collection:
        try:
            validate_namespace(collection)
        except ValidationError as exc:
            return {"error": str(exc)}

    try:
        from ansible_know.config import get_skills_dirs
        from ansible_know.skills import list_skills_sync

        # Include get_skills_dirs() in the executor: async tools always run on
        # the event loop (FastMCP run_in_thread applies to sync tools only).
        def _list_skills() -> list[SkillEntry]:
            return list_skills_sync(get_skills_dirs(), collection)

        return await run_in_executor(_list_skills)
    except Exception as exc:
        return _tool_error(exc, "list_skills")


@_mcp_tool(annotations=ToolAnnotations(readOnlyHint=True, open_world_hint=False))
async def get_skill(
    skill_name: Annotated[
        str,
        "Skill name: a module FQCN (e.g. 'netbox.netbox.netbox_device') or "
        "a collection namespace (e.g. 'netbox.netbox') for the collection-level skill.",
    ],
) -> str | ErrorResponse:
    """Read a specific skill's SKILL.md content by name.

    Searches ``ANSIBLE_KNOW_SKILLS_PATH`` (colon-separated) when set, otherwise
    the single ``SKILLS_DIR``. First match wins.

    Returns: SKILL.md content as str, or {"error": str} on failure/not found.
    """
    logger.info("get_skill name=%r", skill_name)
    try:
        validate_skill_name(skill_name)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know.config import get_skills_dirs
        from ansible_know.skills import get_skill_sync

        # Path resolution (get_skills_dirs) + FS read must stay off the event loop.
        def _read_skill() -> str:
            return get_skill_sync(get_skills_dirs(), skill_name)

        return await run_in_executor(_read_skill)
    except Exception as exc:
        return _tool_error(exc, "get_skill")


@_mcp_tool(annotations=ToolAnnotations(idempotentHint=True, open_world_hint=True))
async def generate_skill(
    module_name: Annotated[str, "Fully-qualified module name (e.g. 'ansible.builtin.copy')"],
    install_to: Annotated[
        str | None,
        "Optional absolute path to install the skill to. Defaults to the project "
        "skills/ directory (via ANSIBLE_KNOW_SKILLS_DIR, or "
        "ANSIBLE_KNOW_PROJECT_DIR/CLAUDE_PROJECT_DIR/cwd + /skills).",
    ] = None,
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> str | ErrorResponse:
    """Generate a skill package for one module.

    Writes SKILL.md + scripts + playbook to disk.
    Returns the SKILL.md content as str, or {"error": str} on failure.
    """
    logger.info("generate_skill module=%r install_to=%r", module_name, install_to)
    await _maybe_warn_upgrade(ctx, collection_handle)
    try:
        validate_fqcn(module_name)
        if install_to:
            validate_install_path(install_to)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import resolution, skills
        from ansible_know.config import SKILLS_DIR

        if ctx:
            await ctx.report_progress(progress=0, total=100)

        state = await _get_state(ctx, collection_handle)
        http_client = _get_http_client(ctx)
        metadata = await resolution.resolve_module_doc(
            module_name, http_client=http_client, galaxy_servers=state.galaxy_servers,
            client_factory=_galaxy_factory(ctx),
            missing_collections=state.missing_collections,
            collections_path=state.collection_manager.get_collections_path(),
        )

        if metadata.get("doc_source") == "unavailable":
            return {"error": metadata.get("error", f"No documentation found for module '{module_name}'.")}

        if ctx:
            await ctx.report_progress(progress=50, total=100)

        fqcn = metadata["module_name"]
        base_dir = validate_install_path(install_to) if install_to else SKILLS_DIR
        collection_dir = skills.collection_skill_name(extract_collection_fqcn(fqcn) or fqcn)
        output_dir = base_dir / collection_dir / skills.fqcn_to_skill_name(fqcn)

        await run_in_executor(skills.write_module_skill_package, output_dir, metadata)
        logger.info("generate_skill wrote to %s", output_dir)

        if ctx:
            await ctx.report_progress(progress=100, total=100)

        return truncate_response(skills.render_module_skill(metadata))
    except ValidationError as exc:
        return {"error": str(exc)}
    except Exception as exc:
        return _tool_error(exc, "generate_skill", extract_collection_fqcn(module_name))


@_mcp_tool(annotations=ToolAnnotations(idempotentHint=True, open_world_hint=True))
async def generate_role_skill(
    role_name: Annotated[str, "Fully-qualified role name (e.g. 'fedora.linux_system_roles.timesync')"],
    install_to: Annotated[
        str | None,
        "Optional absolute path to install the skill to. Defaults to the project "
        "skills/ directory (via ANSIBLE_KNOW_SKILLS_DIR, or "
        "ANSIBLE_KNOW_PROJECT_DIR/CLAUDE_PROJECT_DIR/cwd + /skills).",
    ] = None,
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> str | ErrorResponse:
    """Generate a skill package for one role.

    Writes SKILL.md + assets/playbook.yml to disk (no scripts/).
    Returns the SKILL.md content as str, or {"error": str} on failure.
    """
    logger.info("generate_role_skill role=%r install_to=%r", role_name, install_to)
    await _maybe_warn_upgrade(ctx, collection_handle)
    try:
        validate_fqcn(role_name)
        if install_to:
            validate_install_path(install_to)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import resolution, skills
        from ansible_know.config import SKILLS_DIR

        if ctx:
            await ctx.report_progress(progress=0, total=100)

        state = await _get_state(ctx, collection_handle)
        http_client = _get_http_client(ctx)
        metadata = await resolution.resolve_role_doc(
            role_name, http_client=http_client, galaxy_servers=state.galaxy_servers,
            client_factory=_galaxy_factory(ctx),
            missing_collections=state.missing_collections,
            collections_path=state.collection_manager.get_collections_path(),
        )

        if metadata.get("doc_source") == "unavailable":
            return {"error": metadata.get("error", f"No documentation found for role '{role_name}'.")}

        if ctx:
            await ctx.report_progress(progress=50, total=100)

        base_dir = validate_install_path(install_to) if install_to else SKILLS_DIR
        collection_dir = skills.collection_skill_name(extract_collection_fqcn(role_name) or role_name)
        output_dir = base_dir / collection_dir / skills.role_skill_name(role_name)

        await run_in_executor(skills.write_role_skill_package, output_dir, metadata)
        logger.info("generate_role_skill wrote to %s", output_dir)

        if ctx:
            await ctx.report_progress(progress=100, total=100)

        return truncate_response(skills.render_role_skill(metadata))
    except ValidationError as exc:
        return {"error": str(exc)}
    except Exception as exc:
        return _tool_error(exc, "generate_role_skill", extract_collection_fqcn(role_name))


@_mcp_tool(annotations=ToolAnnotations(idempotentHint=True, open_world_hint=True))
async def generate_plugin_skill(
    plugin_name: Annotated[str, "Fully-qualified plugin name (e.g. 'netbox.netbox.nb_lookup')"],
    plugin_type: Annotated[
        str,
        "Plugin type (lookup, filter, test, connection, become, "
        "strategy, callback, inventory, cache, cliconf, httpapi, "
        "netconf, shell, or vars)",
    ],
    install_to: Annotated[
        str | None,
        "Optional absolute path to install the skill to. Defaults to the project "
        "skills/ directory (via ANSIBLE_KNOW_SKILLS_DIR, or "
        "ANSIBLE_KNOW_PROJECT_DIR/CLAUDE_PROJECT_DIR/cwd + /skills).",
    ] = None,
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> str | ErrorResponse:
    """Generate a skill package for one plugin.

    Writes SKILL.md to disk (no scripts/ or assets/).
    Returns the SKILL.md content as str, or {"error": str} on failure.
    """
    logger.info("generate_plugin_skill plugin=%r type=%r install_to=%r", plugin_name, plugin_type, install_to)
    await _maybe_warn_upgrade(ctx, collection_handle)
    try:
        validate_fqcn(plugin_name)
        validate_plugin_type(plugin_type)
        if install_to:
            validate_install_path(install_to)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import resolution, skills
        from ansible_know.config import SKILLS_DIR

        if ctx:
            await ctx.report_progress(progress=0, total=100)

        state = await _get_state(ctx, collection_handle)
        http_client = _get_http_client(ctx)
        metadata = await resolution.resolve_plugin_doc(
            plugin_name, plugin_type,
            http_client=http_client, galaxy_servers=state.galaxy_servers,
            client_factory=_galaxy_factory(ctx),
            missing_collections=state.missing_collections,
            collections_path=state.collection_manager.get_collections_path(),
        )

        if metadata.get("doc_source") == "unavailable":
            return {"error": metadata.get("error", f"No documentation found for plugin '{plugin_name}'.")}

        if ctx:
            await ctx.report_progress(progress=50, total=100)

        base_dir = validate_install_path(install_to) if install_to else SKILLS_DIR
        collection_dir = skills.collection_skill_name(extract_collection_fqcn(plugin_name) or plugin_name)
        output_dir = base_dir / collection_dir / skills.plugin_skill_name(plugin_name, plugin_type)

        await run_in_executor(skills.write_plugin_skill_package, output_dir, metadata)
        logger.info("generate_plugin_skill wrote to %s", output_dir)

        if ctx:
            await ctx.report_progress(progress=100, total=100)

        return truncate_response(skills.render_plugin_skill(metadata))
    except ValidationError as exc:
        return {"error": str(exc)}
    except Exception as exc:
        return _tool_error(exc, "generate_plugin_skill", extract_collection_fqcn(plugin_name))


@_mcp_tool(annotations=ToolAnnotations(idempotentHint=True, open_world_hint=True))
async def generate_collection_skills(
    collection_namespace: Annotated[str, "Collection namespace (e.g. 'netbox.netbox')"],
    install_to: Annotated[
        str | None,
        "Optional absolute path to install skills to. Defaults to the project "
        "skills/ directory (via ANSIBLE_KNOW_SKILLS_DIR, or "
        "ANSIBLE_KNOW_PROJECT_DIR/CLAUDE_PROJECT_DIR/cwd + /skills).",
    ] = None,
    collection_handle: Annotated[
        str | None, "Session handle returned by ensure_collection. Omit on local stdio; required on remote."
    ] = None,
    ctx: Context | None = None,
) -> GenerateCollectionSkillsResult | ErrorResponse:
    """Batch generate skills for an entire collection.

    Generates/updates the collection MANIFEST.json as a byproduct.
    Updates AGENTS.md in the project root with a managed section
    listing available collections for cross-agent discovery.
    Returns {"succeeded": int, "failed": int, "total": int, "manifest": dict, "collection_skill": str},
    or {"error": str} on failure.

    Module/plugin docs use batched ansible-doc calls. Names missing from a
    batch (or a hard batch failure) are counted in ``failed``; partial batch
    success still writes skills for resolved names.
    """
    logger.info("generate_collection_skills namespace=%r install_to=%r", collection_namespace, install_to)
    await _maybe_warn_upgrade(ctx, collection_handle)
    try:
        validate_namespace(collection_namespace)
        if install_to:
            validate_install_path(install_to)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know import collection_manifest, parser, resolution, skills
        from ansible_know.config import SKILLS_DIR

        state = await _get_state(ctx, collection_handle)
        cpath = state.collection_manager.get_collections_path()

        # Discover modules
        modules = await run_in_executor(
            parser.search_modules, "", collection_filter=collection_namespace,
            collections_path=cpath,
        )

        # Galaxy batch fallback for modules when collection not installed locally
        galaxy_batch_modules: dict[str, Any] = {}
        if not modules:
            batch_result = await resolution.resolve_collection_module_docs(
                collection_namespace,
                http_client=_get_http_client(ctx),
                galaxy_servers=state.galaxy_servers,
                client_factory=_galaxy_factory(ctx),
            )
            if "modules" in batch_result:
                galaxy_batch_modules = batch_result["modules"]

        # Discover roles
        roles_raw = {}
        try:
            roles_raw = await run_in_executor(
                parser.list_roles, collection_filter=collection_namespace,
                collections_path=cpath,
            )
        except (AnsibleDocError, OSError) as exc:
            logger.warning("list_roles failed for %s: %s", collection_namespace, exc)

        plugin_list_results = await resolution.discover_collection_plugins(
            collection_namespace, collections_path=cpath,
        )

        # Combined guard — reject only if ALL content types are empty
        has_plugins = any(plugins for _, plugins in plugin_list_results)
        if not modules and not galaxy_batch_modules and not roles_raw and not has_plugins:
            return {"error": (
                f"No modules, roles, or plugins found in collection '{collection_namespace}'."
                + collection_hint(collection_namespace)
            )}

        plugin_count = sum(len(plugins) for _, plugins in plugin_list_results)
        total = len(modules) + len(galaxy_batch_modules) + len(roles_raw) + plugin_count
        succeeded = 0
        failed = 0
        current = 0
        metadata_list = []

        base_dir = validate_install_path(install_to) if install_to else SKILLS_DIR
        collection_dir_name = skills.collection_skill_name(collection_namespace)

        installed_version = state.collection_manager.list_installed().get(collection_namespace)

        # Generate module skills — batch ansible-doc, then write packages.
        module_metadata_by_fqcn: dict[str, ModuleMetadata] = {}
        if modules:
            try:
                module_metadata_by_fqcn = await run_in_executor(
                    parser.load_module_metadata_batch,
                    sorted(modules),
                    collections_path=cpath,
                )
            except AnsibleDocError as exc:
                logger.warning(
                    "Batch module doc fetch failed for %s: %s",
                    collection_namespace, exc,
                )

        for module_name in sorted(modules):
            if ctx:
                await ctx.report_progress(progress=current, total=total)
            current += 1
            try:
                metadata = module_metadata_by_fqcn.get(module_name)
                if metadata is None:
                    logger.warning("No ansible-doc output for module %s", module_name)
                    failed += 1
                    continue
                metadata_list.append(metadata)

                output_dir = base_dir / collection_dir_name / skills.fqcn_to_skill_name(module_name)
                await run_in_executor(skills.write_module_skill_package, output_dir, metadata)
                succeeded += 1
            except (AnsibleDocError, OSError) as exc:
                logger.warning("Module skill generation failed for %s: %s", module_name, exc)
                failed += 1
            except Exception:
                logger.exception("Module skill generation failed unexpectedly for %s", module_name)
                failed += 1

        # Generate module skills from Galaxy batch (when not installed locally)
        for module_fqcn, module_meta in sorted(galaxy_batch_modules.items()):
            if ctx:
                await ctx.report_progress(progress=current, total=total)
            current += 1
            try:
                metadata_list.append(module_meta)
                output_dir = base_dir / collection_dir_name / skills.fqcn_to_skill_name(module_fqcn)
                await run_in_executor(skills.write_module_skill_package, output_dir, module_meta)
                succeeded += 1
            except (AnsibleDocError, OSError) as exc:
                logger.warning("Module skill generation failed for %s: %s", module_fqcn, exc)
                failed += 1
            except Exception:
                logger.exception("Module skill generation failed unexpectedly for %s", module_fqcn)
                failed += 1

        # Generate role skills
        from ansible_know import resolution

        roles_metadata = []
        for role_fqcn, role_data in sorted(roles_raw.items()):
            if ctx:
                await ctx.report_progress(progress=current, total=total)
            current += 1
            try:
                http_client = _get_http_client(ctx)
                role_meta = await resolution.resolve_role_doc(
                    role_fqcn, http_client=http_client,
                    galaxy_servers=state.galaxy_servers,
                    client_factory=_galaxy_factory(ctx),
                    missing_collections=state.missing_collections,
                    collections_path=cpath,
                )

                if role_meta.get("doc_source") == "unavailable":
                    logger.warning("Role doc unavailable for %s, skipping skill", role_fqcn)
                    failed += 1
                    continue

                entry_points = list(role_data.get("entry_points", {}).keys()) or ["main"]
                has_specs = bool(role_data.get("entry_points", {}))
                roles_metadata.append({
                    "fqcn": role_fqcn,
                    "description": role_data.get("description", ""),
                    "has_argument_specs": has_specs,
                    "entry_points": entry_points,
                })

                output_dir = base_dir / collection_dir_name / skills.role_skill_name(role_fqcn)
                await run_in_executor(
                    skills.write_role_skill_package, output_dir, role_meta,
                )
                succeeded += 1
            except (AnsibleDocError, OSError) as exc:
                logger.warning("Role skill generation failed for %s: %s", role_fqcn, exc)
                failed += 1
            except Exception:
                logger.exception("Role skill generation failed unexpectedly for %s", role_fqcn)
                failed += 1

        # Generate plugin skills — one (chunked) ansible-doc call per plugin type.
        plugins_metadata: list[PluginManifestInput] = []
        for ptype, type_plugins in plugin_list_results:
            sorted_plugins = sorted(type_plugins)
            plugin_metadata_by_fqcn: dict[str, PluginMetadata] = {}
            if sorted_plugins:
                try:
                    plugin_metadata_by_fqcn = await run_in_executor(
                        parser.load_plugin_metadata_batch,
                        sorted_plugins,
                        ptype,
                        collections_path=cpath,
                    )
                except AnsibleDocError as exc:
                    logger.warning(
                        "Batch plugin doc fetch failed for %s type=%s: %s",
                        collection_namespace, ptype, exc,
                    )

            for pfqcn in sorted_plugins:
                if ctx:
                    await ctx.report_progress(progress=current, total=total)
                current += 1
                try:
                    meta = plugin_metadata_by_fqcn.get(pfqcn)
                    if meta is None:
                        logger.warning(
                            "No ansible-doc output for plugin %s (%s)", pfqcn, ptype,
                        )
                        failed += 1
                        continue
                    entry: PluginManifestInput = {
                        "fqcn": pfqcn,
                        "plugin_type": ptype,
                        "description": meta["short_description"],
                        "param_count": len(meta["params"]),
                    }
                    plugins_metadata.append(entry)

                    output_dir = base_dir / collection_dir_name / skills.plugin_skill_name(pfqcn, ptype)
                    await run_in_executor(
                        skills.write_plugin_skill_package, output_dir, meta,
                    )
                    succeeded += 1
                except (AnsibleDocError, OSError) as exc:
                    logger.warning("Plugin skill generation failed for %s: %s", pfqcn, exc)
                    failed += 1
                except Exception:
                    logger.exception("Plugin skill generation failed unexpectedly for %s", pfqcn)
                    failed += 1

        manifest = await run_in_executor(
            collection_manifest.generate_manifest,
            collection_namespace, metadata_list,
            roles_metadata=roles_metadata,
            plugins_metadata=plugins_metadata,
            skills_dir=base_dir,
            collection_version=installed_version,
        )
        await run_in_executor(
            collection_manifest.write_manifest,
            manifest, collection_namespace, skills_dir=base_dir,
        )

        await run_in_executor(
            skills.write_collection_skill_package,
            base_dir / collection_dir_name, collection_namespace,
            metadata_list, installed_version, plugins_metadata,
        )

        from ansible_know.config import get_project_root

        # AGENTS.md is project-root discovery only. Skip when skills were written
        # outside {project_root}/skills (explicit install_to or ANSIBLE_KNOW_SKILLS_DIR).
        project_root = get_project_root()
        project_skills = (project_root / "skills").resolve()
        if project_root.is_dir() and base_dir.resolve() == project_skills:
            try:
                await run_in_executor(skills.update_agents_md, project_root, base_dir)
            except (OSError, ValidationError) as exc:
                logger.warning("AGENTS.md update failed: %s", sanitize_error(str(exc)))
        elif project_root.is_dir():
            logger.debug(
                "Skipping AGENTS.md update: skills dir %s is not %s",
                base_dir, project_skills,
            )

        if ctx:
            await ctx.report_progress(progress=total, total=total)

        logger.info("generate_collection_skills completed: %d/%d succeeded", succeeded, total)
        return {
            "succeeded": succeeded,
            "failed": failed,
            "total": total,
            "manifest": manifest,
            "collection_skill": collection_namespace,
        }
    except ValidationError as exc:
        return {"error": str(exc)}
    except Exception as exc:
        return _tool_error(exc, "generate_collection_skills", collection_namespace)


@_mcp_tool(
    annotations=ToolAnnotations(
        idempotentHint=True, readOnlyHint=False, destructiveHint=True, open_world_hint=False
    )
)
async def package_as_plugin(
    collection: Annotated[
        str,
        "Collection namespace whose generated skills to wrap (e.g. 'netbox.netbox').",
    ],
    output_dir: Annotated[
        str,
        "Parent directory where the Agent Plugin directory will be created "
        "(e.g. '.' or '/tmp/agent-plugins').",
    ],
    source_dir: Annotated[
        str | None,
        "Optional skills root to read from. Defaults to ANSIBLE_KNOW_SKILLS_PATH "
        "or SKILLS_DIR (same roots as list_skills).",
    ] = None,
    plugin_name: Annotated[
        str | None,
        "Optional Agent Plugins manifest name / directory name. Defaults to "
        "'ansible-{collection-kebab}-agentplugin' "
        "(e.g. 'ansible-netbox-netbox-agentplugin'). "
        "Must satisfy Agent Plugins §5.5 (1-64 chars, [a-z0-9.-]).",
    ] = None,
    include_mcp_config: Annotated[
        bool,
        "When true (default), write mcp.json for know-mcp (see mcp_transport).",
    ] = True,
    write_plugin_json: Annotated[
        bool,
        "When true (default), write plugin.json with Agent Plugins v1.0.0 "
        "manifest fields. Required when write_tarball is true.",
    ] = True,
    write_tarball: Annotated[
        bool,
        "When true (default), also write {plugin_name}-{version}.tar.gz beside "
        "the plugin directory (Pulp/AAP-friendly artifact). Requires "
        "write_plugin_json=True.",
    ] = True,
    mcp_transport: Annotated[
        str,
        "MCP transport for mcp.json when include_mcp_config is true: "
        "'stdio' (default, uvx ansible-know-mcp) or 'streamable-http' "
        "(requires mcp_url for an AAP-hosted know-mcp endpoint).",
    ] = "stdio",
    mcp_url: Annotated[
        str | None,
        "Absolute MCP endpoint URL when mcp_transport is 'streamable-http' "
        "(e.g. 'https://aap.example.com/mcp/skills/'). Ignored for stdio.",
    ] = None,
) -> PackageAsPluginResult | ErrorResponse:
    """Wrap already-generated skills into an Agent Plugins directory.

    Does not change ``generate_*`` output layout. Copies
    ``skills/{collection-kebab}/{skill}/`` into
    ``{output_dir}/{plugin}/skills/{skill}/`` and writes ``plugin.json``
    (and optionally ``mcp.json`` + ``.tar.gz``) per the Agent Plugins
    specification. Replaces any existing ``skills/`` tree under the target
    plugin directory (destructive but idempotent).

    Returns: {"collection", "plugin_name", "plugin_dir", "skill_count", "skills",
    "plugin_json", "mcp_json", "archive"} or {"error": str} on failure.
    """
    logger.info(
        "package_as_plugin collection=%r output_dir=%r source_dir=%r "
        "plugin_name=%r mcp_transport=%r",
        collection,
        output_dir,
        source_dir,
        plugin_name,
        mcp_transport,
    )
    try:
        validate_namespace(collection)
        validate_install_path(output_dir)
        if source_dir is not None:
            validate_install_path(source_dir)
        if plugin_name is not None:
            validate_plugin_name(plugin_name)
        if include_mcp_config:
            validate_mcp_transport(mcp_transport)
            if mcp_transport == "streamable-http":
                if not mcp_url:
                    raise ValidationError(
                        "mcp_url is required when mcp_transport is 'streamable-http'."
                    )
                validate_mcp_server_url(mcp_url)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know.config import get_skills_dirs
        from ansible_know.skills import package_as_agent_plugin

        def _package() -> PackageAsPluginResult:
            skills_dirs = (
                [validate_install_path(source_dir)]
                if source_dir is not None
                else get_skills_dirs()
            )
            return package_as_agent_plugin(
                skills_dirs,
                collection,
                validate_install_path(output_dir),
                plugin_name=plugin_name,
                include_mcp_config=include_mcp_config,
                write_plugin_json=write_plugin_json,
                write_tarball=write_tarball,
                mcp_transport=mcp_transport,
                mcp_url=mcp_url,
            )

        return await run_in_executor(_package)
    except Exception as exc:
        return _tool_error(exc, "package_as_plugin")


@_mcp_tool(
    annotations=ToolAnnotations(
        idempotentHint=True, readOnlyHint=False, destructiveHint=True, open_world_hint=False
    )
)
async def package_for_lola(
    collection: Annotated[
        str,
        "Collection namespace whose generated skills to wrap (e.g. 'netbox.netbox').",
    ],
    output_dir: Annotated[
        str,
        "Parent directory where the Lola module directory will be created "
        "(e.g. '.' or '/tmp/lola-modules').",
    ],
    source_dir: Annotated[
        str | None,
        "Optional skills root to read from. Defaults to ANSIBLE_KNOW_SKILLS_PATH "
        "or SKILLS_DIR (same roots as list_skills).",
    ] = None,
    module_name: Annotated[
        str | None,
        "Optional Lola module directory name. Defaults to "
        "'ansible-{collection-kebab}' (e.g. 'ansible-netbox-netbox').",
    ] = None,
    write_market_yml: Annotated[
        bool,
        "When true (default), write lola-market.yml with collection metadata "
        "beside the module skills/ tree.",
    ] = True,
) -> PackageForLolaResult | ErrorResponse:
    """Wrap already-generated skills into a Lola-compatible module directory.

    .. deprecated::
        Prefer :func:`package_as_plugin` (Agent Plugins). Kept for one release
        cycle for backward compatibility.

    Does not change ``generate_*`` output layout. Copies
    ``skills/{collection-kebab}/{skill}/`` into
    ``{output_dir}/{module}/skills/{skill}/`` for marketplace /
    ``lola mod add`` use. Replaces any existing ``skills/`` tree under the
    target module directory (destructive but idempotent).

    Returns: {"collection", "module_name", "module_dir", "skill_count", "skills",
    "market_yml"} or {"error": str} on failure.
    """
    warnings.warn(
        "package_for_lola is deprecated; use package_as_plugin (Agent Plugins)",
        DeprecationWarning,
        stacklevel=2,
    )
    logger.warning("package_for_lola is deprecated; use package_as_plugin")
    logger.info(
        "package_for_lola collection=%r output_dir=%r source_dir=%r module_name=%r",
        collection,
        output_dir,
        source_dir,
        module_name,
    )
    try:
        validate_namespace(collection)
        validate_install_path(output_dir)
        if source_dir is not None:
            validate_install_path(source_dir)
        if module_name is not None:
            validate_lola_module_name(module_name)
    except ValidationError as exc:
        return {"error": str(exc)}

    try:
        from ansible_know.config import get_skills_dirs
        from ansible_know.skills import package_collection_for_lola

        def _package() -> PackageForLolaResult:
            skills_dirs = (
                [validate_install_path(source_dir)]
                if source_dir is not None
                else get_skills_dirs()
            )
            return package_collection_for_lola(
                skills_dirs,
                collection,
                validate_install_path(output_dir),
                write_market_yml=write_market_yml,
                module_name=module_name,
            )

        return await run_in_executor(_package)
    except Exception as exc:
        return _tool_error(exc, "package_for_lola")


_VALID_CACHE_SCOPES = {"galaxy", "docs"}


@_mcp_tool(
    annotations=ToolAnnotations(
        idempotentHint=True, readOnlyHint=False, destructiveHint=False, open_world_hint=False
    )
)
async def clear_cache(
    scope: Annotated[
        str | None,
        "Cache scope to clear: 'galaxy' (version + docs-blob + standalone-role v1 + "
        "collection-search results + collection details), "
        "'docs' (doc manifests), "
        "or omit to clear all caches.",
    ] = None,
) -> ClearCacheResult | ErrorResponse:
    """Clear server caches.

    Clears Galaxy version/docs-blob caches, standalone-role v1 caches,
    collection-search and collection-detail caches, doc manifest/page
    caches, or both.
    Useful when cached data becomes stale during long-running sessions.
    """
    logger.info("clear_cache scope=%r", scope)
    if scope is not None and scope not in _VALID_CACHE_SCOPES:
        return {"error": f"Invalid scope '{scope}'. Must be 'galaxy', 'docs', or omitted for all."}

    cleared: list[str] = []

    try:
        if scope in (None, "galaxy"):
            from ansible_know import galaxy
            galaxy.clear_cache()
            cleared.extend([
                "galaxy_versions", "galaxy_blobs", "galaxy_search",
                "galaxy_details",
            ])
            from ansible_know import galaxy_v1
            galaxy_v1.clear_cache()
            cleared.append("galaxy_v1")

        if scope in (None, "docs"):
            from ansible_know import docs
            docs.clear_cache()
            cleared.extend(["doc_manifests", "doc_pages"])
    except Exception as exc:
        return _tool_error(exc, "clear_cache")

    return {"cleared": cleared}


# --- Resources (read-only data) ---


@mcp.resource("skills://list", name="Available Skills", description="List all generated skill packages")
async def resource_skills_list() -> str:
    import json

    from ansible_know.config import get_skills_dirs
    from ansible_know.skills import list_skills_sync

    # Include get_skills_dirs() in the executor: making this handler async
    # disables FastMCP's sync-handler threadpool offload for static resources.
    def _list_skill_names() -> list[str]:
        return [e["name"] for e in list_skills_sync(get_skills_dirs(), None)]

    names = await run_in_executor(_list_skill_names)
    return json.dumps(names, indent=2)


@mcp.resource(
    "skills://{skill_name}",
    name="Skill Content",
    description="Read a generated skill's SKILL.md by FQCN or collection namespace",
)
async def resource_skill_content(skill_name: str) -> str:
    from ansible_know.config import get_skills_dirs
    from ansible_know.skills import get_skill_sync

    try:
        validate_skill_name(skill_name)
    except ValidationError as exc:
        return str(exc)

    # Path resolution (get_skills_dirs) + FS read must stay off the event loop.
    # Templates do not auto-threadpool sync handlers the way static resources do.
    def _read_skill() -> str:
        return get_skill_sync(get_skills_dirs(), skill_name)

    try:
        return await run_in_executor(_read_skill)
    except FileNotFoundError as exc:
        return str(exc)
    except ValidationError as exc:
        return str(exc)
    except OSError as exc:
        return sanitize_error(str(exc))


@mcp.resource(
    "galaxy://installed",
    name="Installed Collections",
    description="List the local default workspace's collections; HTTP reads return an empty object",
)
async def resource_installed_collections() -> str:
    """Never expose other handles through a resource with no handle argument."""
    if not _is_local_request() or _session_manager is None:
        return "{}"
    state = await _session_manager.get_existing(DEFAULT_HANDLE)
    if state is None:
        return "{}"
    installed = await run_in_executor(state.collection_manager.list_installed)
    return json.dumps(installed, indent=2)


@mcp.resource(
    "server://version",
    name="Server Version",
    description="Installed and latest version info with upgrade status",
)
def resource_server_version() -> str:
    version_info = _shared_state.version_info if _shared_state else None
    if version_info:
        return json.dumps(version_info, indent=2)
    return json.dumps(
        {
            "installed": _VERSION,
            "latest": None,
            "outdated": None,
            "upgrade_command": "uvx --upgrade ansible-know-mcp",
        },
        indent=2,
    )


@mcp.resource(
    "galaxy://servers",
    name="Galaxy Servers",
    description=(
        "List configured Galaxy servers from ansible.cfg. "
        "Shows auth type (token/basic/none) for debugging; credentials are never exposed."
    ),
)
async def resource_galaxy_servers() -> str:
    from ansible_know.galaxy_config import load_galaxy_servers

    # Prefer SharedState populated at lifespan; avoid re-parsing ansible.cfg
    # on the event loop. Fall back via executor when state is unavailable.
    if _shared_state is None:
        servers = await run_in_executor(load_galaxy_servers)
    else:
        servers = _shared_state.galaxy_servers
    return json.dumps([
        {
            "name": s.name,
            "url": s.url,
            "auth": "token" if s.token else ("basic" if s.username else "none"),
            "validate_certs": s.validate_certs,
        }
        for s in servers
    ], indent=2)


@mcp.resource(
    "docs://sources",
    name="Documentation Sources",
    description="List configured documentation manifest sources",
)
def resource_doc_sources() -> str:
    import json

    from ansible_know.config import get_doc_sources

    sources = get_doc_sources()
    result = {}
    for name, cfg in sources.items():
        entry: dict[str, str] = {"description": cfg.get("description", "")}
        if "file" in cfg:
            entry["type"] = "file"
            entry["path"] = cfg["file"]
        elif "url" in cfg:
            entry["type"] = "url"
            entry["url"] = cfg["url"]
        result[name] = entry
    return json.dumps(result, indent=2)


# --- Prompts (reusable templates) ---


@mcp.prompt
def review_playbook(playbook_yaml: str) -> str:
    """Review an Ansible playbook against module documentation and best practices."""
    return (
        "Review the following Ansible playbook for correctness, best practices, "
        "and potential issues. Check that modules are used with correct parameters, "
        "FQCNs are used, and the playbook follows idempotency principles.\n\n"
        "Use the search_modules, search_plugins, get_module_doc, and get_plugin_doc "
        "tools to verify module and plugin usage. For CoP good practices, call "
        "search_docs with source='cop-good-practices' then fetch_doc; this prompt "
        "is not a full CoP audit.\n\n"
        f"```yaml\n{playbook_yaml}\n```"
    )


@mcp.prompt
def explain_module(module_name: str) -> str:
    """Get a detailed explanation of an Ansible module with usage examples."""
    return (
        f"Explain the Ansible module `{module_name}` in detail. "
        "Use the get_module_doc tool to fetch its full documentation, then provide:\n\n"
        "1. What the module does and when to use it\n"
        "2. Required vs optional parameters with descriptions\n"
        "3. A practical example playbook\n"
        "4. Common pitfalls or gotchas"
    )


@mcp.prompt
def explain_plugin(plugin_name: str, plugin_type: str) -> str:
    """Get a detailed explanation of an Ansible plugin with usage examples."""
    return (
        f"Explain the Ansible {plugin_type} plugin `{plugin_name}` in detail. "
        "Use the get_plugin_doc tool to fetch its full documentation, then provide:\n\n"
        "1. What the plugin does and when to use it instead of a module\n"
        "2. Parameters with descriptions\n"
        "3. A practical usage example (Jinja2 expression, inventory file, or ansible.cfg)\n"
        "4. Common pitfalls or gotchas"
    )


@mcp.prompt
def generate_role(role_purpose: str, modules: str) -> str:
    """Generate an Ansible role skeleton using specified modules."""
    return (
        f"Generate an Ansible role that: {role_purpose}\n\n"
        f"Use the following modules: {modules}\n\n"
        "Use get_module_doc for each module to get correct parameter names. "
        "Follow these conventions:\n"
        "- Use FQCNs for all modules\n"
        "- Prefix all variables with the role name\n"
        "- Put user-facing defaults in defaults/main.yml\n"
        "- Include meta/argument_specs.yml for validation\n"
        "- Ensure idempotency with changed_when on command/shell tasks\n"
        "- Add a README.md with example playbooks"
    )


@mcp.prompt
def find_collection(platform_or_use_case: str) -> str:
    """Guide the agent through discovering, installing, and exploring a collection."""
    return (
        f"Find an Ansible collection for: {platform_or_use_case}\n\n"
        "Follow these steps:\n"
        "1. Use search_collections to find relevant collections on Galaxy\n"
        "2. Pick the best match (prefer high download count, non-deprecated)\n"
        "3. Use ensure_collection to install it for this session\n"
        "4. Use get_collection_manifest to see all available modules and roles\n"
        "5. Use get_module_doc, get_role_doc, or get_plugin_doc on relevant content to understand usage"
    )


def main():
    """Entry point for the MCP server."""
    from ansible_know.cli import parse_args

    config = parse_args()
    kwargs: dict[str, Any] = {}
    if config.transport == "http":
        kwargs.update(host=config.host, port=config.port)
    mcp.run(transport=config.transport, **kwargs)


if __name__ == "__main__":
    main()
