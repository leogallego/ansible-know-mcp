# CLAUDE.md

## Project

Ansible Know MCP Server — module and role discovery, documentation search, and skill generation for AI agents via the Model Context Protocol.

## Quick Start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

Runtime requirement: `ansible-core` must be installed in the same environment (for `ansible-doc`).

## Architecture

Layer rules, hard checks, and known exceptions live in
`docs/architecture/service-contracts.md` (ADRs under `docs/architecture/adr/`).
PR / branch architecture review: use portable skill `git-review` (wired via
`.git-pipeline.yml`); Python style via `pep8-review`. Do not revive a project
`pr-architecture-review` skill — update contracts/ADRs when architecture drifts.

```
src/ansible_know/
├── server.py              # FastMCP server: 22 tools, 6 resources, 5 prompts (entrypoint)
├── parser.py              # ansible-doc wrapper — module discovery and metadata extraction
├── resolution.py          # local-then-Galaxy doc resolution + multi-server search
├── readme_parser.py       # Parse Galaxy role README HTML into structured data
├── skills.py              # skill rendering + package writing (Jinja2)
├── async_utils.py         # run_in_executor — blocking-to-async bridge (Foundation)
├── config.py              # paths, constants, doc source registry
├── collection_manifest.py # collection-level MANIFEST.json generation/caching
├── docs.py                # multi-manifest documentation client (httpx)
├── text_utils.py          # RTD + Red Hat markdown cleaning (Foundation)
├── galaxy.py              # Galaxy v3 API client — search, docs-blob, format conversion
├── galaxy_v1.py           # Galaxy v1 API client — standalone role search and README fetch
├── redhat_docs.py         # Red Hat Documentation MCP client — JSON-RPC over Streamable HTTP (External Access)
├── tagging.py             # Tag derivation from module metadata (Foundation)
├── manifest_builder.py    # Build-time: generate doc manifests from objects.inv/sitemap
├── data/                  # Shipped JSON doc manifests (ansible-core, lint, navigator, AAP 2.5/2.6/2.7, etc.)
└── templates/             # Jinja2 templates for skill packages
```

## MCP Tools

| Tool | Type | Description |
|------|------|-------------|
| `search_modules` | read-only | Find modules by keyword |
| `search_plugins` | read-only | Find plugins by keyword (lookup, filter, inventory, etc.) |
| `get_module_doc` | read-only | Get full module documentation |
| `get_plugin_doc` | read-only | Get full plugin documentation |
| `get_role_doc` | read-only | Get full role documentation (local or Galaxy README) |
| `search_standalone_roles` | read-only | Search Galaxy standalone (legacy v1) roles by keyword |
| `get_standalone_role_doc` | read-only | Structured docs for a 2-part `namespace.role` from Galaxy README HTML |
| `search_docs` | read-only | Search conceptual doc manifests (pass `source=` for CoP / AAP / lint) |
| `fetch_doc` | read-only | Fetch a docs.ansible.com, docs.redhat.com, or CoP raw GitHub README.adoc page as clean Markdown |
| `search_collections` | read-only | Search Galaxy for collections by keyword |
| `get_collection_manifest` | read-only | Compute a fresh collection summary without reading/writing project manifest caches |
| `get_collection_docs` | read-only | Get all module docs for a collection from Galaxy |
| `ensure_collection` | idempotent write | Install a collection for this session |
| `list_skills` | read-only | List generated skills |
| `get_skill` | read-only | Read a skill's content |
| `generate_skill` | idempotent write | Generate a skill package for one module |
| `generate_plugin_skill` | idempotent write | Generate a skill package for one plugin |
| `generate_role_skill` | idempotent write | Generate a skill package for one role |
| `generate_collection_skills` | idempotent write | Batch generate skills for a collection |
| `package_as_plugin` | idempotent write | Wrap generated skills into an Agent Plugins directory (+ optional `.tar.gz`, stdio/streamable-http) |
| `package_for_lola` | idempotent write | Deprecated: wrap skills into a Lola module (prefer `package_as_plugin`) |
| `clear_cache` | idempotent write | Clear Galaxy and/or doc manifest caches |

## MCP Resources

| URI | Description |
|-----|-------------|
| `skills://list` | List all generated skill packages |
| `skills://{skill_name}` | Read a skill's SKILL.md by FQCN |
| `galaxy://installed` | Local default workspace only; HTTP reads return `{}` to preserve client isolation |
| `galaxy://servers` | List configured Galaxy servers with auth type |
| `server://version` | Installed/latest version info with upgrade status |
| `docs://sources` | List configured doc manifest sources |

## MCP Prompts

| Prompt | Description |
|--------|-------------|
| `review_playbook` | Review a playbook against module docs |
| `explain_module` | Detailed module explanation with examples |
| `explain_plugin` | Detailed plugin explanation with usage examples |
| `generate_role` | Generate a role skeleton using specified modules |
| `find_collection` | Guide through search, install, and explore workflow |

## Key Patterns

- All `parser.py` functions call `subprocess.run()`. The server wraps them via `asyncio.run_in_executor()`.
- Tool functions use lazy imports for `parser` and `skills` to avoid importing ansible-core at startup.
- All inputs are validated (FQCN format, path traversal, length limits) before processing.
- Error messages are sanitized to strip filesystem paths.
- `docs.py` fetches manifests via httpx, caches per-source in a dict.
- `galaxy.py` provides async Galaxy v3 API client with version/docs-blob caching and format conversion.
- `get_module_doc` falls back to Galaxy docs-blob when local collection is missing.
- Lifespan checks PyPI for newer versions (non-blocking, 3s timeout, `ANSIBLE_KNOW_SKIP_UPDATE_CHECK=1` to suppress).
- First tool call emits a single `ctx.warning()` if outdated; `server://version` resource exposes the cached result.
- Tests mock `_run_ansible_doc` — no real `ansible-doc` needed.
- `readme_parser.py` parses Galaxy role README HTML using stdlib `html.parser`. Handles four variable documentation patterns: tables, heading-per-variable, code-block-per-variable, and graceful degradation.
- `get_role_doc` uses three-tier resolution: local ansible-doc → Galaxy readme_html → graceful degradation.
- `text_utils.clean_rtd_markdown` (Foundation) strips breadcrumbs/artifacts from RTD markdown responses.
- `fetch_doc_content` in `docs.py` uses Cloudflare's `Accept: text/markdown` content negotiation, raises `AnsibleKnowError` on content-type mismatch, size/token limits, or redirect to unexpected domain.
- Doc manifests shipped as JSON in `src/ansible_know/data/`, loaded from disk (no HTTP at startup).
- `manifest_builder.py` generates manifests at build time from objects.inv and sitemap sources (requires `[build]` optional deps: `sphobjinv`, `defusedxml`).
- `redhat_docs.py` (`RedHatDocsClient`) connects to `docs-mcp.api.redhat.com` via JSON-RPC over Streamable HTTP. **Deprecated (#300)**: sends no `Authorization` header, so the GA endpoint rejects it with HTTP 401. Manages MCP sessions lazily (connect on first fetch, auto-reconnect on 404 expiry). Lives in `SharedState` — transport client, not a data cache. Removal targeted at #301 (0.15/0.16).
- `fetch_doc` routes `docs.redhat.com` URLs through `RedHatDocsClient`, `docs.ansible.com` URLs through Cloudflare content negotiation, and CoP good-practices raw GitHub README.adoc URLs through `docs.fetch_cop_content` (`clean_asciidoc`). On a typed MCP HTTP 401, `fetch_redhat_doc` falls back to the unauthenticated public-HTML fetch (`fetch_redhat_doc_http`) and logs provenance; if retrieval also fails, the error carries fixed GA-server guidance (`GA_SERVER_HINT`) — HTTP 401 is the only auth trigger, never string matching or bare 403. Connecting the GA server in the client does not authenticate the nested client.
- `search_docs` source routing: `ansible-core` (or omit) for official HOWTO; `ansible-lint` for rules; matching ecosystem source for navigator/builder/creator/molecule; `aap-2.5`/`aap-2.6`/`aap-2.7` for AAP product; `cop-good-practices` for CoP opinionated practices (users often say "best practices" — do not invent `cop-best-practices`). Omitting `source` may miss CoP — retry with `source="cop-good-practices"`. GitHub Pages `redhat-cop.github.io/automation-good-practices` is citation only.
- RTD Search API (`_search_rtd_api`) is Sphinx gap-fill only: unknown `source` errors with valid keys; `topic`/`audience`/`core_only` still suppress RTD; AAP/CoP misses return `[]` and do not call `_search_rtd_api`. Do not add `source` to `has_filters`.
- `text_utils.clean_redhat_markdown` strips Red Hat docs boilerplate (Legal Notice, Copy link artifacts).
- AAP 2.5/2.6/2.7 doc manifests shipped as static JSON in `data/`, built by `scripts/build_aap_manifests.py`.

## Testing

```bash
pytest tests/ -v                          # unit tests only (mocked, no ansible-core needed)
pytest tests/ --run-integration           # include integration tests (needs ansible-core + network)
ruff check src/ tests/                    # lint
pytest --cov=ansible_know                 # coverage report
```

Unit tests mock `_run_ansible_doc` — no ansible-core needed. Integration tests (`tests/integration/`) hit real ansible-doc and Galaxy API, skipped by default.

## Registration

Development (from project root):
```bash
claude mcp add ansible-know -- uv run --directory . ansible-know-mcp
```

Global (after pip install or via uvx):
```bash
claude mcp add --scope user ansible-know -- uvx ansible-know-mcp
```

## Commits & Attribution

Attribution is **provider-agnostic**. AI-assisted commits and PRs use a single
trailer regardless of which tool/model did the work:

```
Assisted-by: LLM
```

Do **not** add provider- or model-specific trailers (e.g. `Co-Authored-By: Claude …`,
`Assisted-by: Cursor …`, `🤖 Generated with Claude Code`). This overrides any
harness-default attribution. The same value is set in `.git-pipeline.yml`
(`attribution:`); keep the two in sync.
