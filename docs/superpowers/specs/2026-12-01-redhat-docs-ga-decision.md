# Decision memo: Future of the Red Hat Docs integration (GA docs MCP server)

**Date:** 2026-12-01
**Status:** Recommendation only — no implementation in this change
**Supersedes:** the 2026-11-04 OAuth diagnostic handoff (archived copy at
`~/.opencode/plan/ansible-know-redhat-docs-oauth-handoff.md` on the author's
machine — not a repo artifact) as the decision-of-record; that handoff remains
the evidence base for the OAuth failure mode. Key evidence is restated here so
this memo stands alone.

---

## 1. Situation (verified against current code, v0.13.0)

The prior diagnosis was re-verified against the current tree; line references have shifted but all findings hold:

| Prior claim | Current state | Verdict |
|---|---|---|
| `config.py ~298-301`: `ANSIBLE_KNOW_REDHAT_DOCS_MCP_URL` | `config.py:298-301`, default `https://docs-mcp.api.redhat.com/mcp` | Confirmed |
| `redhat_docs.py ~125-155` MCP initialize | `redhat_docs.py:125-155` | Confirmed |
| `redhat_docs.py ~180-196` tool calls | `redhat_docs.py:180-196` (`_call_tool`) | Confirmed |
| `redhat_docs.py ~239-248` `_mcp_headers()` — no `Authorization` | `redhat_docs.py:239-248` | Confirmed — still no auth header of any kind |
| `redhat_docs.py ~450-493` public-HTML fallback, not triggered on 401 | `redhat_docs.py:450-493` (`fetch_redhat_doc`); fallback triggers **only** on upstream URL-validation rejection (`_MCP_URL_REJECTION_RE`) | Confirmed — a 401 is a hard failure |
| `ANSIBLE_KNOW_RTD_TOKEN` is Read the Docs | `config.py:303-308` | Confirmed, unrelated |

**Correction to the task brief:** ansible-know does **not** ship `redhat_docs_search` / `redhat_docs_fetch` as its own tools. Those are the *upstream* MCP tool names. ansible-know's public surface is:

- `fetch_doc` (`server.py:854-902`) — routes `docs.redhat.com` URLs to the nested MCP client (`server.py:885-891`); `docs.ansible.com` and CoP raw GitHub URLs are unaffected.
- `search_docs` (`server.py:804`) — for `aap-2.5/2.6/2.7` sources this searches **shipped local manifests** (`src/ansible_know/data/aap_*_manifest.json`). It never touches the network and is unaffected by the 401.

This matters: **the blast radius of the 401 is exactly one code path** — `fetch_doc` with a `docs.redhat.com` URL. Search already works offline and needs no migration.

### Full dependency inventory for `redhat_docs.py`

| Consumer | Nature | Impact of removal |
|---|---|---|
| `server.py:215,228` — lifespan creates `RedHatDocsClient(http_client=…)` into `SharedState` | Runtime, transport only | Remove instantiation |
| `state.py:29,129` — `SharedState.redhat_client` (typed, TYPE_CHECKING import) | Runtime type | Remove field |
| `server.py:885-891` — `fetch_doc` routing for `docs.redhat.com` | Runtime | Reroute to fallback/typed error |
| `redhat_docs.py:413-447` — `fetch_redhat_doc_http` (unauthenticated HTTP + HTML→markdown) | Runtime, **no MCP dependency** | **Keep** — this is the auth-free path |
| `text_utils.py` — `clean_redhat_markdown`, `html_to_markdown` | Runtime, shared | **Keep** — `html_to_markdown` also used by `docs.py:660` |
| `scripts/build_aap_manifests.py:33-37` — builds shipped AAP manifests from the MCP landing pages (uses `RedHatDocsClient`, `_alternate_redhat_doc_url`, `_html_looks_soft_404`) | **Build-time only** | Needs a rebuild story (see §5 open questions) |
| `tests/test_redhat_docs.py`, `tests/test_docs.py:1537+`, `tests/test_server.py:3250`, `tests/integration/test_redhat_docs_live.py` | Tests | Rework per §6 |
| `CLAUDE.md:39,112`, `docs/architecture/service-contracts.md:35,68,228` | Docs | Update |
| `server://version` resource, skill generation, docs-blob manifests, `ANSIBLE_KNOW_DOC_SOURCES` | — | **No dependency found.** Skill generation and Galaxy paths never import `redhat_docs`. |

## 2. Options assessed

### Option 2 — Implement OAuth (authorization-code + PKCE) inside ansible-know

**Reject.** The handoff confirmed the upstream metadata: authorization server `mcp-auth.api.redhat.com`, dynamic registration endpoint, PKCE S256, public client (`token_endpoint_auth_method: none`), refresh grant. Technically feasible. But:

- **Browser flow from a stdio server under `uvx`**: ansible-know is launched by the AI client as a subprocess with no TTY contract, no GUI, and a lifetime tied to the parent client. We would have to (a) open a local loopback listener, (b) print/print-to-stderr a URL and hope the user sees it, (c) block the tool call for minutes — or fail fast and ask the user to retry. Every major client (OpenCode, Claude Code, Codex, Cursor, VS Code) already implements this flow **natively, correctly, with secure token storage**.
- **Credential storage**: a uvx-cached process has no keychain story. Keyring backends are an extra dependency and still awkward under ephemeral uvx environments; file-based storage means writing OAuth refresh tokens next to the user's project. This is exactly the class of credential handling the handoff warned to avoid.
- **Refresh maintenance**: session-expiry handling, scope negotiation (note the upstream discrepancy: auth-server metadata lists only `offline_access`, the resource challenge demands `api.graphql` — we'd own that edge case forever), token revocation, clock skew, 401-after-refresh races.
- **Overlap**: ~100% overlap with the GA server's own client-side auth. We would be re-implementing the client half of a protocol whose server we don't control, to proxy a capability the GA server already exposes directly.

Maintenance cost: high and permanent. User benefit over "add the GA server to your client": zero.

### Option 3 — Bearer-token injection (`ANSIBLE_KNOW_REDHAT_DOCS_TOKEN`)

**Reject as a shipped feature; note as a possible undocumented/advanced escape hatch later if a real user asks.**

- Red Hat SSO tokens are short-lived; the refresh token is the durable secret, and asking users to paste long-lived credentials into an env var in `opencode.json` / shell profiles is worse security posture than native client OAuth (the handoff explicitly preferred not to have users paste tokens into chat or project config).
- There is no documented "personal access token" for this endpoint — the only way to obtain a token is to perform the OAuth dance yourself (e.g. curl through `mcp-auth.api.redhat.com`), which is not a user path.
- Cost is small, but it legitimizes a credential-handling surface we'd then have to keep secure (redaction in `sanitize_error`, no logs) and support, for a path we intend to delete.
- If we ever do add it: one-line change in `_mcp_headers()` + config constant + redaction tests. It does not block Option 1/4 work.

### Option 1 — Deprecate and remove the internal tools now

**Right destination, wrong as an immediate step.** Removing the nested MCP client today makes `fetch_doc` on `docs.redhat.com` a hard error for every existing user, on the same release the GA server is merely "now documented." Some users' runtimes cannot fetch docs.redhat.com directly (the handoff recorded an edge **403 Access Denied** for a plain HTTP fetch from a diagnostic runtime — likely datacenter/egress filtering). Immediate removal converts a partially-working path into guidance only. But as a *destination* it is correct: the nested client is a redundant, always-broken re-implementation of what clients now do natively.

### Option 4 — Hybrid (recommended, as a staged transition)

**Adopt**, with an explicit convergence to Option 1.

- Detect auth failure (401 from the MCP endpoint, or `WWW-Authenticate: Bearer` challenge) and respond in tiers:
  1. **Try the existing unauthenticated HTTP fallback** (`fetch_redhat_doc_http`) — it needs no credentials, already handles `/html/` rewrites, soft-404s, HTML→markdown, token gating, and is tested. Today it only triggers on URL-rejection; widen the trigger to include 401. Log clearly that the result came via the fallback.
  2. If the fallback also fails, return an **actionable error** that (a) names the cause (upstream requires OAuth), (b) points at the GA MCP server with copy-paste config for major clients, (c) notes that `search_docs` local manifests remain available.
- Keep `fetch_doc`'s signature, URL validation, and result shape unchanged — no breaking change for any caller whose fallback succeeds.
- Announce deprecation of the nested MCP client in the same release; remove it one or two releases later, leaving `fetch_doc` → `fetch_redhat_doc_http` (plus the typed GA-server error) as the permanent shape.

Why this ordering beats both pure options: users get working fetches again without credentials; we stop investing in the MCP session/protocol client (session management, SSE parsing, 404-reconnect, the `_unwrap_mcp_result` envelope hack) which is the bulk of the module's complexity; and nobody sees a silent behavior change — every path either logs its provenance or returns guidance.

## 3. Recommendation

**Option 4 now, Option 1 as the target state.**

Rationale in one line: the GA server already does the thing better (native OAuth, prompt-injection hardening, Red-Hat-maintained), our nested client has never worked for authenticated users and cannot be fixed without re-implementing client OAuth that every client already has, but the unauthenticated HTTP fallback lets us keep `fetch_doc`'s `docs.redhat.com` promise through the transition instead of breaking it.

What ansible-know stays focused on (its actual unique value, untouched by this change): Galaxy collection discovery, module/plugin/role docs, docs-blob manifests, skill generation, and the shipped local doc manifests (including AAP search).

## 4. Migration notes for users

- **`search_docs` with AAP sources (`aap-2.5/2.6/2.7`)**: **no change, no action.** These are local manifests; they never used the MCP endpoint and continue to work offline.
- **`search_docs` with `ansible-core`, `ansible-lint`, etc.**: no change (also local/RTD-backed, unrelated to this endpoint).
- **`fetch_doc` on `docs.redhat.com` URLs**: today → raw `401 Unauthorized`. After: usually succeeds via unauthenticated HTTP fetch (log line notes the fallback); when the runtime cannot reach docs.redhat.com directly, a typed error with GA-server setup instructions.
- **Setup for full fidelity (recommended for all users)**: connect the GA server in your AI client, once:
  - OpenCode: `opencode mcp add redhat-docs --url https://docs-mcp.api.redhat.com/mcp` then `/mcps` → authenticate (OAuth, refresh tokens stored by the client).
  - Claude Code / Codex / Cursor / VS Code: streamable-HTTP entry, url `https://docs-mcp.api.redhat.com/mcp` — per-client config snippets to be included verbatim in the README (taken from the official GA docs at migration time, not now).
  - Agent-facing guidance: our `fetch_doc` docstring and the server instructions (`server.py:269-272`) will mention that Red Hat product docs retrieval may delegate to the GA server when connected.
- **No config removal in the transition**: `ANSIBLE_KNOW_REDHAT_DOCS_MCP_URL` keeps working through the deprecation window; removal coincides with client removal (with a documented one-release warning if it was explicitly set — detectable via `os.environ`).

## 5. Implementation outline for the chosen option (file-level; NOT implemented here)

### Release N (hybrid + deprecation announcement)

1. **`src/ansible_know/redhat_docs.py`**
   - New: `_is_auth_failure(exc)` — recognize `httpx.HTTPStatusError` with status 401 (and optionally 403 with the `WWW-Authenticate: Bearer` challenge shape recorded in the handoff) raised from `connect()`/`_call_tool()`.
   - `fetch_redhat_doc()`: extend the two existing fallback branches' predicate — fall back to `fetch_redhat_doc_http` on URL-rejection **or** auth failure. On fallback, `logger.info("… served via unauthenticated docs.redhat.com HTTP fallback (MCP endpoint requires OAuth) …")`.
   - New: `GA_SERVER_HINT` constant holding the actionable multi-line message (endpoint URL, `opencode mcp add …` example, pointer to README section). The typed error raised when both paths fail composes this message; must pass through `sanitize_error` and contain no session IDs/headers.
   - Keep `RedHatDocsClient` untouched this release (deprecated, still constructed) — minimizes churn and keeps `build_aap_manifests.py` working.
2. **`src/ansible_know/server.py`**
   - `fetch_doc` docstring + server-instruction string: note the fallback and GA-server recommendation.
   - No routing change in release N.
3. **`src/ansible_know/errors.py`** (or wherever `AnsibleKnowError` lives): no change expected; verify `sanitize_error` doesn't strip the guidance message's URLs.
4. **`README.md` + `CLAUDE.md`**: new section "Red Hat product documentation" — GA server setup snippets, the deprecation notice, the note that `search_docs` manifests are unaffected.
5. **`CHANGELOG.md`**: deprecation entry with explicit removal target release.
6. **Tests** (`tests/test_redhat_docs.py`, `tests/test_docs.py`):
   - 401 from `connect()` → falls back to HTTP; asserts `fetch_redhat_doc_http` called (patch as existing tests at `test_redhat_docs.py:399+` already do).
   - 401 on `_call_tool` mid-session → fallback.
   - Fallback success → result shape unchanged, provenance logged (caplog assert).
   - Fallback failure (e.g. HTTP 403 edge case) → error message contains the GA hint and no session/token material.
   - URL-rejection fallback behavior unchanged (regression).

### Release N+1 or N+2 (removal)

1. **`redhat_docs.py`**: delete `RedHatDocsClient`, `connect`, `_call_tool`, `parse_mcp_sse`, `_mcp_headers`, `_unwrap_mcp_result`, `_McpSessionExpired`, `_MAX_RETRIES`, `_MAX_RESPONSE_SIZE` (~200 lines). Keep: `fetch_redhat_doc_http`, `_http_get_*`, `_alternate_redhat_doc_url`, soft-404/HTML helpers, `_finalize_doc_result`, `clean_redhat_markdown` usage. `fetch_redhat_doc` collapses to a thin wrapper (validate → HTTP fetch → finalize → typed error with GA hint on failure).
2. **`state.py`**: drop `SharedState.redhat_client` and the TYPE_CHECKING import.
3. **`server.py`**: drop lifespan construction (`:215,228`); `fetch_doc`'s `docs.redhat.com` branch calls the wrapper directly.
4. **`config.py`**: remove `REDHAT_DOCS_MCP_URL`; if the env var is set at startup, log a one-time warning pointing at the GA server.
5. **`scripts/build_aap_manifests.py`**: rebuild path must move off the nested client — see open questions; interim, manifests are shipped artifacts and only need rebuilding when AAP versions change.
6. **Tests**: delete MCP-session/client unit tests and the live integration test's MCP section; keep and extend the HTTP-fallback tests (they already form the bulk of `test_redhat_docs.py:399-664`).
7. **Docs**: `CLAUDE.md` architecture table, `docs/architecture/service-contracts.md` (External Access row), README.

## 6. Risks and open questions

**Risks**

- **R1 — Public-HTML reachability is not guaranteed.** The handoff recorded an edge `403 Access Denied` for a direct docs.redhat.com fetch from a diagnostic (likely datacenter) runtime. The fallback is therefore a *probability improvement*, not a fix; the typed GA-server error is the guaranteed-usable path. Mitigation: never silently downgrade — always log/error with guidance.
- **R2 — HTML conversion fidelity gap.** The GA server returns native markdown (and our MCP path returned Cloudflare-quality markdown); the HTTP path converts HTML with `html_to_markdown`. Modular AAP guides ~1MB; the 5MB cap and existing soft-404/rewrite logic mitigate, but content quality for `html-single` books may degrade. Acceptable for a fallback tier.
- **R3 — Manifest rebuild pipeline.** `build_aap_manifests.py` depends on the nested client for landing-page JSON. After removal, rebuilds need either (a) running the script with an authed `ANSIBLE_KNOW_REDHAT_DOCS_MCP_URL` pointing at a proxy during the transition, or (b) an HTTP-scraping path, or (c) manual export via the GA server through a configured client. Must be resolved *before* removal, not after.
- **R4 — Behavior-change messaging.** A 401-triggered fallback changes observable behavior (success instead of error). Boundary requires guidance, not silence: the log line + README + CHANGELOG cover this; no user-facing result-shape change.
- **R5 — Scope discrepancy upstream.** Auth-server metadata lists `offline_access` only; resource challenge demands `api.graphql` (handoff §"Authorization-server metadata"). Irrelevant if we don't do OAuth — but it kills Option 2 as a "quick" alternative and is worth remembering if anyone re-proposes it.

**Open questions**

- **Q1 — Does the GA server cover all doc sources our manifests cover?** Our `search_docs` sources are ansible-core, lint, navigator, builder, creator, molecule (docs.ansible.com — *not* Red Hat docs, unaffected), AAP 2.5/2.6/2.7 (manifests), and CoP good practices (raw GitHub — unaffected). The GA server covers docs.redhat.com broadly (not just AAP), so it *adds* coverage rather than needing to match ours. No gap identified, but the official GA docs page (403 from this runtime) should be re-read at implementation time to confirm scope and any rate limits.
- **Q2 — Does the GA server return token counts** (analogous to our `x-markdown-tokens` header on docs.ansible.com, or our `estimate_tokens` + `max_tokens` gate)? Unknown from available evidence. If it doesn't, users relying on `max_tokens` for docs.redhat.com URLs get that guarantee only from our fallback path — a reason to keep the fallback even after GA adoption, and a README caveat.
- **Q3 — Do users exist who depend on the nested client's non-auth'd behavior?** Unknown; the handoff says it has "never worked for authenticated users," implying it may have worked pre-auth. The two-tier transition (fallback first, removal later) gives a full release cycle to find out via the deprecation notice.
- **Q4 — Landing pages.** `_finalize_doc_result` raises on JSON landing pages ("Use search_docs to find specific guide URLs"). The HTTP fallback inherits this. Confirm GA server's fetch tool handles landing pages (it may return JSON too); guidance text should not promise otherwise.
- **Q5 — Does OpenCode/other clients' native connection replace `fetch_doc` entirely for Red Hat docs?** Effectively yes for connected users; our README should position `fetch_doc`'s Red Hat path as fallback-grade. This also argues for eventually re-scoping `validate_doc_url` messaging if `docs.redhat.com` support is dropped entirely (not planned in this memo's horizon).

## 7. Deprecation timeline

| Release | Change |
|---|---|
| **0.14.0** (N) | Hybrid tiering (401 → HTTP fallback → typed GA-hint error); README/CHANGELOG deprecation notice; `ANSIBLE_KNOW_REDHAT_DOCS_MCP_URL` documented as deprecated-but-functional |
| **0.15.0 / 0.16.0** (N+1/N+2) | Remove nested MCP client, `SharedState.redhat_client`, config constant (with set-env warning); manifest-rebuild story resolved (R3); keep HTTP fallback + GA-hint error permanently |
