# Ansible Know MCP Server

The Ansible knowledge engine for AI agents — discover collections, understand modules, and generate reusable skills via MCP.

A community proof of concept built with spec-driven AI-assisted development.

```
┌──────────────────────────────────────────────────────────────────────┐
│  >_  ansible-know-mcp                                          [x]  │
├──────────────────────────────────────────────────────────────────────┤
│                                                                      │
│  > I need to create an AWS EC2 instance with Ansible                 │
│                                                                      │
│    Let me find the right collection and module.                      │
│                                                                      │
│      * search_collections("aws ec2")                                 │
│        amazon.aws                          12.3M downloads           │
│                                                                      │
│      * get_module_doc("amazon.aws.ec2_instance")                     │
│        name, image_id, instance_type, state, key_name, tags...       │
│                                                                      │
│      → generate_skill("amazon.aws.ec2_instance")                     │
│        Loaded skill: ec2_instance (12 params, 3 examples)            │
│                                                                      │
│    I have everything I need. Instance type, AMI, and name?           │
│                                                                      │
├──────────────────────────────────────────────────────────────────────┤
│  > t3.micro, Fedora Linux 44, web-server █                           │
└──────────────────────────────────────────────────────────────────────┘

              DISCOVER ──→ LEARN ──→ SKILL ──→ BUILD
```

## What It Does

Ansible Know is the **learn** layer for AI agents working with Ansible:

- **Galaxy collection discovery** — search 2000+ collections by keyword, ranked by download count
- **Multi-server Galaxy support** — query public Galaxy, private Automation Hub, and AAP Gateway in parallel
- **Module, role, and plugin documentation** — structured parameter specs, examples, and metadata with Galaxy fallback
- **Documentation search** — find conceptual guides from Ansible's AI-friendly docs, fetch full pages as Markdown
- **Collection management** — auto-install collections and get collection-level overviews
- **Skill generation** — create ready-to-use skill packages that teach agents how to use specific modules, roles, and plugins
- **Resources and prompts** — browse skills, doc sources, and Galaxy servers; pre-built templates for playbook review, module explanation, and role generation

Together with [Ansible Devtools MCP](https://github.com/ansible/ansible-dev-tools) (create + test) and [AAP MCP](https://github.com/ansible/aap-mcp-server) (deploy), this enables the full autonomous cycle: **learn -> create -> test -> deploy**.

```
 Agent's MCP servers:

 +----------------------------+  +--------------------------+  +--------------+
 | Ansible Know               |  | Ansible Devtools         |  | AAP MCP      |
 | (this project)             |  |                          |  |              |
 |                            |  | CREATE                   |  |              |
 | search_collections         |  | ansible_create_*         |  | controller.* |
 | search_modules             |  | build_ee                 |  | eda.*        |
 | search_plugins             |  | setup_environment        |  | gateway.*    |
 | get_module_doc             |  | environment_info         |  | galaxy.*     |
 | get_plugin_doc             |  |                          |  |              |
 | get_role_doc               |  | TEST                     |  |              |
 | search_standalone_roles    |  |                          |  |              |
 | get_standalone_role_doc    |  |                          |  |              |
 | get_collection_docs        |  | ansible_lint             |  |              |
 | get_collection_manifest    |  | ansible_navigator        |  |              |
 | search_docs                |  |                          |  |              |
 | fetch_doc                  |  | REFERENCE                |  |              |
 | ensure_collection          |  | zen_of_ansible           |  |              |
 | generate_skill             |  |                          |  |              |
 | generate_role_skill        |  |                          |  |              |
 | generate_plugin_skill      |  |                          |  |              |
 | generate_collection_skills |  |                          |  |              |
 | list_skills / get_skill    |  |                          |  |              |
 | package_as_plugin          |  |                          |  |              |
 | package_for_lola           |  |                          |  |              |
 | clear_cache                |  |                          |  |              |
 |                            |  |                          |  |              |
 | LEARN                      |  | CREATE + TEST            |  | DEPLOY       |
 +----------------------------+  +--------------------------+  +--------------+
```

## Installation

Using `uvx` (recommended):

```bash
uvx ansible-know-mcp
```

Using `pip`:

```bash
pip install ansible-know-mcp
```

**Requirement:** `ansible-core` must be installed in the same Python environment (provides `ansible-doc`).

## Usage

### Claude Code

```bash
# Project-scoped
claude mcp add ansible-know -- uvx ansible-know-mcp

# Available in all projects
claude mcp add --scope user ansible-know -- uvx ansible-know-mcp
```

### VS Code / Cursor

Add to `.vscode/mcp.json` in your workspace:

```json
{
  "servers": {
    "ansible-know": {
      "command": "uvx",
      "args": ["ansible-know-mcp"],
      "type": "stdio",
      "env": {
        "ANSIBLE_KNOW_PROJECT_DIR": "${workspaceFolder}"
      }
    }
  }
}
```

Skill packages default to `{project}/skills/`. Claude Code injects
`CLAUDE_PROJECT_DIR` automatically; set `ANSIBLE_KNOW_PROJECT_DIR` for other
clients. After `generate_collection_skills`, a managed section in `AGENTS.md`
points host agents at that tree.

#### Pairing with Ansible Devtools MCP (next-mcp)

know-mcp and next-mcp use different env vars. To share one skills directory,
also configure next-mcp's local skill source (extension setting
`ansibleEnvironments.skillSources`, or `ANSIBLE_SKILL_SOURCES`):

```json
{
  "ansibleEnvironments.skillSources": [
    {
      "id": "know-generated",
      "type": "local",
      "url": "${workspaceFolder}/skills",
      "trust": "community"
    }
  ]
}
```

Use `{id, type, url, trust}` — next-mcp's loader expects `url` (directory path),
not `path`/`repo` alone. Until next-mcp expands local scan depth past one level,
`skill_*` tools see collection-level `SKILL.md` files; nested module skills remain
available to host agents via the `AGENTS.md` pointer. See
`docs/superpowers/specs/2026-08-02-skill-discoverability-alignment.md`.

### Any MCP client

The server communicates over stdio by default:

```bash
uvx ansible-know-mcp
```

### HTTP Transport

Run as a standalone HTTP server for shared/remote access:

```bash
# HTTP on default port (8080)
ansible-know-mcp --transport http

# Custom host and port
ansible-know-mcp --transport http --host 10.0.0.1 --port 9090

# Via environment variables (useful for containers)
export ANSIBLE_KNOW_TRANSPORT=http
export ANSIBLE_KNOW_PORT=8080
ansible-know-mcp
```

Connect from any MCP client using the streamable HTTP URL:
`http://<host>:8080/mcp`

> **Security**: HTTP mode has no built-in authentication. Deploy behind a
> reverse proxy with authentication/authorization, or use only on trusted
> networks.

### Docker

Build and run from source:

```bash
docker build -t ansible-know-mcp .
docker run -p 7860:7860 ansible-know-mcp
```

Connect from any MCP client using the streamable HTTP URL:
`http://localhost:7860/mcp`

### Remote MCP (Hugging Face Spaces)

A public instance is available as a remote MCP server:

**Claude Code:**
```bash
claude mcp add ansible-know --transport http https://know.ansible.ar/mcp
```

**VS Code / Cursor** (`.vscode/mcp.json`):
```json
{
  "servers": {
    "ansible-know": {
      "type": "http",
      "url": "https://know.ansible.ar/mcp"
    }
  }
}
```

### Full stack

```json
{
  "mcpServers": {
    "ansible-know":     { "command": "uvx", "args": ["ansible-know-mcp"] },
    "ansible-devtools": { "command": "ade", "args": ["mcp"] },
    "aap":              { "command": "aap-mcp-server" }
  }
}
```

## Tools

### Discovery

| Tool | Description |
|------|-------------|
| `search_collections(query, tags?)` | Search Ansible Galaxy for collections by keyword, ranked by download count. Results are cached per server/query/tags for 15 minutes (memory-only); per-collection detail lookups are cached too, so repeat queries pay the enrichment cost once; `clear_cache(scope="galaxy")` invalidates |
| `search_modules(keyword, namespace?)` | Find modules by keyword in name or description (up to 50 matches). Multi-word queries match entries containing every word |
| `search_plugins(keyword, namespace?, plugin_type?)` | Find plugins by keyword (lookup, filter, inventory, callback, etc.). Multi-word queries match entries containing every word |
| `get_module_doc(module_name)` | Full structured docs: params, examples, API detection. Falls back to Galaxy if not installed locally |
| `get_plugin_doc(plugin_name, plugin_type)` | Full structured plugin documentation with Galaxy fallback |
| `get_role_doc(role_name)` | Role documentation with three-tier resolution: local ansible-doc, Galaxy README, or graceful degradation |
| `search_standalone_roles(query, tags?)` | Search Galaxy standalone (legacy v1) roles by keyword |
| `get_standalone_role_doc(role_name)` | Structured docs for a 2-part `namespace.role` from Galaxy README HTML |
| `get_collection_docs(collection_namespace, version?)` | Get all module docs for a collection from Galaxy in a single call |
| `get_collection_manifest(collection_namespace)` | Fresh collection overview; does not read/write project MANIFEST.json caches |
| `search_docs(query, source?, topic?, audience?, core_only?)` | Search documentation manifests for conceptual guides (up to 20 matches). Multi-word queries fall back to ranked partial matches when nothing matches every word. Use `source="cop-good-practices"` for CoP good practices / "best practices" questions. |
| `fetch_doc(url, max_tokens?)` | Fetch a docs.ansible.com, docs.redhat.com, or CoP raw GitHub README.adoc URL (from search_docs) as clean Markdown |

`search_docs` `source=` routing:

| Need | `source=` |
|------|-----------|
| Official HOWTO (playbooks, vault, inventory syntax) | `ansible-core` (or omit) |
| ansible-lint rules / profiles | `ansible-lint` |
| Navigator / builder / creator / molecule | matching source name |
| AAP product manuals | `aap-2.5` / `aap-2.6` / `aap-2.7` |
| CoP opinionated practices (role design, naming, CaC, Git; users often say **best practices**) | **`cop-good-practices`** (not `cop-best-practices`) |
| Unsure which corpus | omit `source` (CoP may be missing; retry with `cop-good-practices`) |

Published CoP site (citation only, not a fetch_doc URL): https://redhat-cop.github.io/automation-good-practices/

### Collection management

| Tool | Description |
|------|-------------|
| `ensure_collection(collection_namespace, version?)` | Install a collection to a temporary directory for this session |

### Skills

| Tool | Description |
|------|-------------|
| `list_skills()` | List all generated skills |
| `get_skill(skill_name)` | Read a skill's SKILL.md content |
| `generate_skill(module_name, install_to?)` | Generate a skill package for one module |
| `generate_role_skill(role_name, install_to?)` | Generate a skill package for one role |
| `generate_plugin_skill(plugin_name, plugin_type, install_to?)` | Generate a skill package for one plugin |
| `generate_collection_skills(collection_namespace, install_to?)` | Batch generate skills for an entire collection |
| `package_as_plugin(collection, output_dir, source_dir?, plugin_name?, include_mcp_config?, write_plugin_json?, write_tarball?, mcp_transport?, mcp_url?)` | Wrap generated skills into an Agent Plugins directory (`plugin.json` + flat `skills/` + optional `mcp.json` + `.tar.gz`; stdio or streamable-http; does not change `generate_*` layout) |
| `package_for_lola(collection, output_dir, source_dir?, module_name?, write_market_yml?)` | **Deprecated** — prefer `package_as_plugin`. Wrap generated skills into a Lola module directory |

### Maintenance

| Tool | Description |
|------|-------------|
| `clear_cache(scope?)` | Clear Galaxy and/or doc manifest caches |

## Resources

| URI | Description |
|-----|-------------|
| `skills://list` | List all generated skill packages |
| `skills://{skill_name}` | Read a skill's SKILL.md content by FQCN |
| `galaxy://installed` | Local stdio: default workspace collections only. HTTP: `{}` (no cross-client listing) |
| `galaxy://servers` | List configured Galaxy servers (names, URLs, auth types — never credentials) |
| `server://version` | Installed and latest version info with upgrade status |
| `docs://sources` | List configured documentation manifest sources |

## Prompts

| Prompt | Description |
|--------|-------------|
| `review_playbook(playbook_yaml)` | Review a playbook against module docs and best practices |
| `explain_module(module_name)` | Detailed module explanation with usage examples |
| `explain_plugin(plugin_name, plugin_type)` | Detailed plugin explanation with usage examples |
| `generate_role(role_purpose, modules)` | Generate a role skeleton using specified modules |
| `find_collection(platform_or_use_case)` | Guide through search, install, and explore workflow |

## Multi-server Galaxy Support

Ansible Know reads `[galaxy_server.*]` sections from `ansible.cfg` (resolved in standard order: `ANSIBLE_CONFIG` env, `./ansible.cfg`, `~/.ansible.cfg`, `/etc/ansible/ansible.cfg`):

```ini
# ansible.cfg
[galaxy_server.automation_hub]
url = https://hub.example.com/api/galaxy/
token = my-token

[galaxy_server.public_galaxy]
url = https://galaxy.ansible.com/api/
```

- Token auth, basic auth, and per-server TLS verification
- SSO `auth_url` must use HTTPS, even when certificate verification is disabled.
  Token exchange does not follow redirects; configure the final token endpoint.
- `search_collections` queries all configured servers in parallel, merging results with source attribution
- `get_module_doc` / `get_role_doc` Galaxy fallback tries servers in priority order
- Public Galaxy is appended as a final fallback; opt out with `ANSIBLE_KNOW_NO_PUBLIC_GALAXY=1`
- Per-server env var overrides: `ANSIBLE_GALAXY_SERVER_{NAME}_{KEY}` (matches ansible-core behavior)
- View configured servers via the `galaxy://servers` resource

## Red Hat product documentation

`fetch_doc` for `docs.redhat.com` URLs is served by a **deprecated nested MCP
client** that sends no credentials, so the Red Hat Documentation MCP server
(`https://docs-mcp.api.redhat.com/mcp`) rejects it with HTTP 401. When that
happens, ansible-know tries the three-stage fallback:

1. **Nested MCP fetch** (deprecated, unauthenticated) — rejected with HTTP 401
   by the GA endpoint.
2. **Public-HTML fallback** — an unauthenticated HTTP fetch of the same
   `docs.redhat.com` page, converted from HTML to Markdown. A log line records
   the fallback. This path usually works, but it is *not guaranteed*: some
   runtimes (datacenter/filtered egress) cannot reach `docs.redhat.com`
   directly, and HTML conversion can lose fidelity versus native Markdown
   (large `html-single` books in particular).
3. **Actionable failure** — if public retrieval also fails, the error explains
   the cause (the MCP endpoint requires OAuth), includes the failure summary
   (HTTP status or exception type — never raw upstream text or credentials),
   and shows how to connect the GA server directly.

`search_docs` with the `aap-2.5` / `aap-2.6` / `aap-2.7` sources searches
**shipped local manifests** — they never touch the network and are unaffected.
Other sources (ansible-core, ansible-lint, navigator, builder, creator,
molecule, `cop-good-practices`) are also unaffected. Domain-style source names
such as `source="docs.redhat.com"` are not built-in; use `docs://sources` to
list valid keys.

### Recommended: connect the GA MCP server directly

For full fidelity (native Markdown, Red-Hat-maintained prompt-injection
hardening), connect the GA MCP server in your AI client once. It uses
Streamable HTTP with browser-based Red Hat SSO; your client handles sign-in
and token refresh, and credentials are stored by the client — **no token env
vars, exports, or pasting**.

**Important:** connecting the GA server creates *separate* tools
(`redhat_docs_search` / `redhat_docs_fetch`). It does **not** authenticate
ansible-know's nested client or reroute its calls automatically; ask your
agent to use the GA server's fetch tool for Red Hat pages.

**OpenCode:**

```bash
opencode mcp add red-hat-documentation --url https://docs-mcp.api.redhat.com/mcp
```

Remote servers use OAuth by default and require an absolute URL. Run
`opencode mcp list` to check the connection; if it shows *needs
authentication*, open OpenCode, run `/mcps`, select the server, and sign in
(or run `opencode mcp auth red-hat-documentation`).

**Claude Code:**

```bash
claude mcp add --transport http --scope user red-hat-documentation \
  https://docs-mcp.api.redhat.com/mcp
claude mcp list   # verify; first use opens a Red Hat SSO browser window
```

**Codex** (`~/.codex/config.toml`; `auth = "oauth"` is the default):

```toml
[mcp_servers.red-hat-documentation]
url = "https://docs-mcp.api.redhat.com/mcp"
scopes = ["offline_access", "api.graphql"]
```

Then authenticate inside a session with `/mcp login red-hat-documentation`
(Codex CLI ≥ 0.161.0), or run `codex mcp login red-hat-documentation` from a
terminal.

**Cursor** (Cursor Settings → Tools & MCP → Add Custom MCP → `mcp.json`):

```json
{
  "mcpServers": {
    "red-hat-documentation": {
      "type": "streamable-http",
      "url": "https://docs-mcp.api.redhat.com/mcp"
    }
  }
}
```

**VS Code:** tools palette → *MCP: Add Server…* → *HTTP (HTTP or
Server-Sent Events)* → enter the URL below as the Server URL and
`red-hat-documentation` as the Server ID. VS Code generates an editor-managed
`mcp.json` (workspace `.vscode/mcp.json`, or the user-profile file via
*MCP: Open User Configuration*) with a different shape than Cursor — note
`"servers"` and `"type": "http"`:

```json
{
  "servers": {
    "red-hat-documentation": {
      "type": "http",
      "url": "https://docs-mcp.api.redhat.com/mcp"
    }
  }
}
```

> Red Hat's official guides sometimes abbreviate the endpoint without the
> `https://` scheme; the full URL above is the form clients accept
> (OpenCode explicitly requires an absolute URL).

Authoritative setup guides (per-client procedures, configuration schemas, and
SSO behavior): [Red Hat Documentation MCP server — Get
started](https://docs.redhat.com/en/documentation/mcp_server_for_red_hat_documentation/current),
[OpenCode MCP servers](https://opencode.ai/v2/docs/mcp-servers/), and
[VS Code MCP configuration reference](https://code.visualstudio.com/docs/copilot/reference/mcp-configuration).

Caveats: whether the GA server returns token counts comparable to ansible-know's
`max_tokens` gating has not been established. The nested client's fetch does
*not* inherit the GA server's hardening, and connecting it does not repair the
auth-blocked `scripts/build_aap_manifests.py` rebuild path.

### Deprecation timeline

- **Now (0.14.0):** the nested MCP client is deprecated but still constructed;
  `ANSIBLE_KNOW_REDHAT_DOCS_MCP_URL` is deprecated but still honored (it does
  not gain an auth header).
- **Target 0.15/0.16 ([#301](https://github.com/leogallego/ansible-know-mcp/issues/301)):**
  the nested client and the config constant are removed; `fetch_doc` keeps the
  public-HTML fallback plus the GA-server guidance error permanently.

## Configuration

| Environment Variable | Description | Default |
|---------------------|-------------|---------|
| `ANSIBLE_KNOW_SKILLS_DIR` | Explicit skills directory for writes / single-path reads (wins over project-dir chain) | *(not set)* |
| `ANSIBLE_KNOW_SKILLS_PATH` | Colon-separated skills dirs for `list_skills` / `get_skill` / `skills://*` (like `$PATH`; first match wins). When set, replaces the single-dir search. Include the write directory (project `skills/` or `ANSIBLE_KNOW_SKILLS_DIR`) in this list if generated skills should remain discoverable | *(not set)* |
| `ANSIBLE_KNOW_PROJECT_DIR` | Project root; skills go to `{root}/skills` | *(not set)* |
| `CLAUDE_PROJECT_DIR` | Same as project dir when set by Claude Code | *(not set)* |
| *(skills fallback)* | If none of the above are set | `cwd/skills/` |
| `ANSIBLE_KNOW_DOC_SOURCES` | JSON dict of doc manifest sources | Built-in ansible-core source |
| `ANSIBLE_KNOW_GALAXY_URL` | Galaxy API base URL | `https://galaxy.ansible.com` |
| `ANSIBLE_KNOW_SKIP_UPDATE_CHECK` | Set to `1` to disable PyPI version check at startup | *(not set)* |
| `ANSIBLE_KNOW_NO_PUBLIC_GALAXY` | Set to `1` to suppress auto-appending public Galaxy | *(not set)* |
| `ANSIBLE_KNOW_REDHAT_DOCS_MCP_URL` | **Deprecated** (nested MCP client, see "Red Hat product documentation"). Still honored through the deprecation window; removed with the client in #301. Does not gain an auth header | Built-in endpoint |

## Upgrading

| Method | Command |
|--------|---------|
| `uvx` | `uvx --upgrade ansible-know-mcp` |
| `pip` | `pip install --upgrade ansible-know-mcp` |
| Claude Code | `uvx --upgrade ansible-know-mcp` then restart Claude Code |
| VS Code / Cursor | `uvx --upgrade ansible-know-mcp` then reload window |
| Local dev | `git pull && uv sync` |

> **Note:** `uvx` caches the installed version and does not auto-upgrade on new releases.
> To always run the latest version (at the cost of slower startup):
> `claude mcp add ansible-know -- uvx --upgrade ansible-know-mcp`

## Deployment

### Hugging Face Spaces

Deploy as a remote MCP server on [Hugging Face Spaces](https://huggingface.co/docs/hub/spaces):

1. Create a new Space with **SDK: Docker**
2. The Space's `README.md` must include YAML frontmatter:
   ```yaml
   ---
   title: Ansible Know MCP
   emoji: "\U0001F4DA"
   sdk: docker
   app_port: 7860
   ---
   ```
3. Push this repository (or set it as the Space's linked repo)
4. The included `Dockerfile` builds and starts the server automatically

> **Note:** Free-tier Spaces sleep after inactivity. MCP clients will see
> connection errors until the Space wakes up (~30-60s cold start). Use
> a paid Space or a keep-alive ping for production use.

**Custom domain** (optional):

1. In the Space settings, go to **Custom domains**
2. Add your domain (e.g., `know.ansible.ar`)
3. Create a CNAME record pointing to `<owner>-<space-name>.hf.space`
4. HF provisions a TLS certificate automatically

**Environment variables** (set in Space settings):

| Variable | Required | Description |
|----------|----------|-------------|
| `ANSIBLE_KNOW_SKILLS_DIR` | No | Defaults to `./skills/` (ephemeral in container) |
| `ANSIBLE_KNOW_NO_PUBLIC_GALAXY` | No | Set to `1` to disable public Galaxy fallback |

### Generic Docker

The `Dockerfile` works with any container platform (Fly.io, Railway, Cloud Run, etc.):

```bash
docker build -t ansible-know-mcp .
docker run -p 8080:7860 ansible-know-mcp
```

Override defaults with environment variables:

```bash
docker run -p 9090:9090 \
  -e ANSIBLE_KNOW_PORT=9090 \
  ansible-know-mcp
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, testing,
architecture guidelines, and how to add new MCP tools.

## Acknowledgments

The skill generation approach in this project was inspired by [AnsibleClaw](https://github.com/micytao/AnsibleClaw) by Michael Tao — a skill generation framework that converts Ansible modules into portable AI agent skill packages.

## License

GPL-3.0-or-later
