# Red Hat Docs hybrid fallback and GA migration (#300) Implementation Plan

## Goal and approval boundary

Implement Phase 1 of
[`2026-12-01-redhat-docs-ga-decision.md`](../specs/2026-12-01-redhat-docs-ga-decision.md):
when the nested MCP fetch receives HTTP 401, attempt the existing public-HTML
fetch, then return actionable GA-server guidance if retrieval also fails.
Deprecate the nested MCP integration without removing it.

**This document is a handoff, not an execution record.** Stop after writing and
reviewing the plan. Implementation belongs in a fresh session with explicit
approval. No runtime code, tests, dependencies, package versions, manifests,
or user configuration are changed by this planning task.

Tracking:

- Spec: PR [#299](https://github.com/leogallego/ansible-know-mcp/pull/299), merged.
- Implementation: [#300](https://github.com/leogallego/ansible-know-mcp/issues/300).
- Later removal: [#301](https://github.com/leogallego/ansible-know-mcp/issues/301).
  The out-of-scope removal reference in #300's body currently points to itself;
  #301 is the intended reference.

## Baseline and isolated workspace

- Planned against `main` at `654908f` (merged #303), package version **0.13.1**.
  Recheck symbols rather than trusting the older spec's line numbers.
- The primary checkout was clean and already current after fetch and
  `git pull --ff-only origin main`. Its branch was not switched.
- This plan lives in the separate linked worktree named
  `redhat-docs-300-plan`, on branch `docs/redhat-docs-300-plan`.
- A fresh implementation session should use its own worktree and branch,
  e.g. `fix/300-redhat-docs-hybrid-fallback`, based on current `origin/main`.
  Read this plan from the planning worktree if it has not yet been committed.
  Do not reset, switch branches in, clean, or borrow another session's checkout.
- Follow `CONTRIBUTING.md`, `CLAUDE.md`, `.git-pipeline.yml`, and the service
  contracts. Use available review skills required by the repository; do not
  assume skills named in historical plans are installed.

## Verified seams and implementation decisions

1. `server.fetch_doc` validates its URL, then dispatches `docs.redhat.com` to
   `redhat_docs.fetch_redhat_doc`. Leave this routing and public signature intact.
   The upstream tool names are not tools exposed by ansible-know.
2. `fetch_redhat_doc` currently catches only `AnsibleKnowError`.
   A 401 from `RedHatDocsClient.connect` or `_call_tool` is an
   `httpx.HTTPStatusError`, so it bypasses the fallback.
3. **Use HTTP 401 only as the new auth trigger in Phase 1.** The issue allows
   optional challenged-403 handling; defer it. Bare 403, 429, 5xx, timeouts,
   session-expiry exhaustion, and arbitrary error text must not acquire a new
   fallback behavior. A string containing `401` or `needs_auth` is not a typed
   auth signal. Supporting a structured `needs_auth` response requires a
   verified upstream payload/schema and regression fixture first.
4. Keep both existing URL-rejection routes: raised domain error and short
   tool-text rejection. A successful MCP result must never invoke public HTTP.
5. **No credential transfer or automatic delegation.** Connecting the GA server
   in the AI client creates separate tools; it does not authenticate this
   nested client or reroute an ansible-know call automatically.
6. `sanitize_error` only removes filesystem paths. It is not a secret scrubber.
   Build new guidance and log messages from fixed text, bounded status codes,
   and exception type names, never raw exception text, response bodies,
   headers, session identifiers, or the configured endpoint override.
7. Preserve `FetchDocResult` (`content`, `title`, `tokens`, `source_url`),
   `ErrorResponse` (`error`), and registered-tool `isError` behavior.
   Do not add a success-warning/provenance field or a new MCP tool.
8. Preserve URL validation and the allowlist. The GA **MCP endpoint** is setup
   guidance, not a document URL; do not add it to `ALLOWED_DOC_HOSTS`.
   Keep CoP's raw-GitHub restrictions and the HTTP helper's Red Hat host check.
9. Keep existing token-limit, landing-page, conversion, size, rewrite, and
   soft-404 behavior. Do not describe a token-budget rejection as an inability
   to authenticate. Existing Red Hat finalization estimates tokens **after**
   `truncate_response`; this plan does not silently fix that separate budget
   limitation or claim it measures the entire original document.

## File-level scope

| File | Planned change |
|------|----------------|
| `src/ansible_know/redhat_docs.py` | Narrow 401 classifier, explicit auth fallback, credential-safe guidance, attempt/success provenance, updated docstrings |
| `src/ansible_know/server.py` | Agent-facing `fetch_doc` documentation and workflow instructions only; leave routing, lifespan, and error infrastructure intact |
| `tests/test_redhat_docs.py` | Auth/fallback/error-safety tests and existing-path regressions |
| `tests/test_docs.py` | Preserve local AAP search, source-key errors, and Red Hat finalization behavior |
| `tests/test_server.py` | Public dispatch, validation, and registered MCP success/error contract tests |
| `README.md` | GA-server client setup, limitations, deprecation and source-routing guidance |
| `CLAUDE.md` | Accurate description of the deprecated nested client and fallback |
| `docs/architecture/service-contracts.md` | Document the additional fallback condition without changing layers or ownership |
| `CHANGELOG.md` | Unreleased fix and deprecation entries linking #300/#301 |

No planned changes to `errors.py`, `types.py`, `config.py`, `state.py`,
`validation.py`, dependency/lock files, skill generation, shipped manifests,
or `scripts/build_aap_manifests.py`. Keep `RedHatDocsClient` and its low-level
protocol/session behavior intact during Phase 1.

## Ordered implementation tasks (next session only)

### Task 1: Establish baseline and write failing regressions

- [ ] Create/verify the isolated implementation worktree and branch.
- [ ] Create an environment there with `uv sync --frozen --extra dev --extra build`.
  Do not reuse or modify the main checkout's environment; do not update the lock.
- [ ] Run the full unit suite and lint before edits, saving the baseline results.
  The merged #295 DNS guard stays enabled; tests must not contact Red Hat,
  Galaxy, PyPI, or other external services.
- [ ] In `tests/test_redhat_docs.py`, add `_is_auth_failure` predicate tests:
  real `httpx.Request`/`Response` plus `raise_for_status`, not string-only mocks.
  Assert true for 401 and false for bare/challenged 403, 404, 429, 500,
  transport errors, and `AnsibleKnowError("401 needs_auth")`.
- [ ] Exercise the real nested client against mocked HTTP responses:
  initialize returns 401; and initialize/initialized succeed but `tools/call`
  returns 401. Assert one public fallback, no auth retry loop, and propagation
  of the original `url`, `max_tokens`, and injected `http_client`.
- [ ] Add a full mocked POST-to-GET success flow, not only a patched fallback:
  assert cleaned content/title, positive tokens, canonical `source_url`,
  unchanged result keys, and no OAuth/session headers added to the GET.
- [ ] Add fallback-failure, policy-error, and logging tests specified below.
- [ ] Run the new selection; verify failures are the intended missing behavior,
  not an accidental unmocked network call or malformed mock response.

Focused commands:

```bash
uv run pytest tests/test_redhat_docs.py -v
uv run pytest tests/test_docs.py -k 'Redhat or Aap or Source' -v
```

### Task 2: Implement the narrow fallback and safe failure guidance

- [ ] Add `_is_auth_failure(exc: BaseException) -> bool`. Inspect exception type
  and `response.status_code`; do not parse `str(exc)` or follow arbitrary
  exception chains. It is used only for the error from the MCP fetch.
- [ ] Catch `(AnsibleKnowError, httpx.HTTPStatusError)` around
  `client.fetch(url)`. Distinguish auth from URL rejection; re-raise unrelated
  failures unchanged. Preserve the missing-client error.
- [ ] On auth failure, attempt `fetch_redhat_doc_http` once. Leave the helper's
  existing rewrite retry as-is. Do not bypass its validation, disable TLS,
  add credentials, or probe/refresh OAuth.
- [ ] Use a small private retrieval-error subtype of `AnsibleKnowError` within
  `redhat_docs.py` to distinguish expected HTTP retrieval failures from
  finalization/policy failures. Scope translation to the HTTP retrieval and
  response/content-validation portion of `fetch_redhat_doc_http`; leave URL
  validation before it and `_finalize_doc_result` outside it. Preserve existing
  error wording where practical for existing direct-helper/URL-rejection
  callers. Do not create a broad shared exception hierarchy for this change.
- [ ] In the auth-fallback path only, translate that retrieval failure into an
  `AnsibleKnowError` with fixed GA guidance and a safe cause summary (exception
  type and HTTP status where known). Do not concatenate either upstream error's
  raw text. Apply `sanitize_error` at the existing server boundary; verify the
  guidance survives. Do not wrap arbitrary programming errors or cancellation.
- [ ] Keep `max_tokens` and landing-page finalization errors actionable and
  unchanged rather than replacing them with an auth-required message.
- [ ] Leave the pre-existing URL-rejection fallback's error semantics unchanged;
  this task adds auth guidance to the new auth branch, not every historical
  fallback failure.

Suggested fixed `GA_SERVER_HINT` content (wordsmith without changing meaning):

> Connect the GA MCP server for Red Hat Documentation directly in your AI
> client: https://docs-mcp.api.redhat.com/mcp (Streamable HTTP, OAuth).
> OpenCode: `opencode mcp add redhat-docs --url https://docs-mcp.api.redhat.com/mcp`,
> then `/mcps` to sign in. Use that server's fetch tool for this page.
> Setup for other clients: README "Red Hat product documentation".
> `search_docs(source="aap-2.7", ...)` and the other shipped AAP manifests still
> work locally. Connecting the GA server does not authenticate this nested client.

Prefix that hint with the factual cause: the nested MCP endpoint returned
HTTP 401 and public-HTML retrieval failed. Do not imply that signing in will
make a retry of the same ansible-know tool succeed, that public HTTP always
works, or that the fallback inherits the GA server's prompt-injection hardening.

Logging assertions:

- [ ] INFO records an **attempt** after MCP 401, explicitly naming public HTTP
  and the GA migration guidance; do not claim success at this point.
- [ ] INFO records **success** only after the helper returns, with a stable
  `docs.redhat.com` provenance label. No raw URL/query or endpoint override is
  needed in new records. Existing URL-rejection warnings remain.
- [ ] Failure yields guidance through the existing expected-error boundary;
  no new raw traceback/headers/body logging. Scope credential-safety assertions
  to the new path; do not turn this into a global logging redesign.

Required failure cases:

- [ ] 401 followed by HTML 403, connection/timeout error, or not-found content:
  guidance present; safe status/type visible where available; no success log.
- [ ] Synthetic sentinel values embedded in MCP headers, response body,
  endpoint-override query, and exception text never appear in new error/log
  output. Use invented sentinels only; never read real credential stores.
- [ ] HTTP fallback token-budget rejection still contains `max_tokens` and
  its remediation. Validate forwarding with `max_tokens=1` and a real mocked
  HTML document; the existing similarly named test does not actually supply
  `max_tokens`.
- [ ] Unexpected exceptions and cancellation propagate to their established
  boundaries rather than becoming auth-required errors.

### Task 3: Pin public contracts and unaffected paths

- [ ] In `tests/test_server.py`, add Red Hat dispatch tests using injected
  shared state/client mocks. Invalid document URLs must return before either
  backend is invoked. Ansible and CoP routes must still select their own backend.
- [ ] Exercise the registered tool via the existing in-memory FastMCP client
  pattern (`TestMcpIsErrorContract`, `raise_on_error=False`): fallback success
  is not an error; auth + retrieval failure has `isError=true`, with the same
  guidance in structured and text payloads. Keep lifespan/update checks mocked
  and every HTTP interaction local/mocked.
- [ ] In `tests/test_docs.py`, prove a shipped AAP manifest search works without
  either remote backend, and that an AAP miss does not invoke RTD search.
- [ ] Explicitly cover `search_docs(source="docs.redhat.com", ...)`: it is not
  a built-in source key today. Preserve the helpful unknown-source error with
  valid keys; document `aap-2.5`/`aap-2.6`/`aap-2.7` or `docs://sources`.
  Do not silently alias a domain to one AAP release.
- [ ] Retain all existing MCP-success, URL-rejection exception/text, generic
  error non-fallback, URL validation, redirect rejection, size, soft-404,
  canonical rewrite, HTML conversion, and client-ownership regressions.

### Task 4: Migration documentation and agent-facing messaging

- [ ] Add README section **Red Hat product documentation**, covering the
  three stages (MCP 401 -> public HTML -> actionable failure), differences in
  fidelity/reachability, and the direct GA connection as the recommended path.
- [ ] Verify copy-paste setup for **OpenCode, Claude Code, Codex, Cursor, and
  VS Code** against current official GA and client documentation. Include
  per-client commands/config paths, Streamable HTTP transport, and sign-in
  steps. Link the authoritative sources. Do not guess JSON shapes or copy
  real user config. If a vendor page is inaccessible, use another official
  source and clearly record any remaining verification gap before PR review.
- [ ] Explain browser SSO/refresh belong to the client. No token env var,
  credential export, auth-cache reuse, or user token-pasting is required.
- [ ] Explain local AAP manifest search is unchanged, domain-style source
  names are not built-in, other doc sources remain supported, and GA token
  counts/`max_tokens` parity have not been established.
- [ ] Document `ANSIBLE_KNOW_REDHAT_DOCS_MCP_URL` as deprecated but still honored
  in Phase 1. It does not gain an auth header. Do not claim retaining the
  client repairs the currently auth-blocked manifest builder.
- [ ] Update `server.py` instructions and `fetch_doc` docstring, `CLAUDE.md`,
  and the service contract's Red Hat fallback description. Keep tool counts,
  schemas, routing, layer direction, and client ownership unchanged.
- [ ] Add Unreleased Fixed/Deprecated entries. The spec proposes Phase 1 in
  0.14.0 and removal in 0.15/0.16; treat these as release targets, not a version
  bump in this PR or unconditional removal promises.

## Verification, commits, and review gate

All commands below are for the **future implementation session**, not evidence
that they were run for this plan:

```bash
uv run pytest tests/test_redhat_docs.py tests/test_docs.py tests/test_server.py tests/test_validation.py -v
uv run ruff check src/ tests/
uv run pytest tests/ -v
git diff --check
```

- [ ] Record baseline, regression red/green, and final results. Preserve the
  hermetic guards and distinguish skipped optional tests from passing coverage.
- [ ] Required CI covers Python 3.10-3.13. Preserve the Python floor, classic
  `httpx`, dependency bounds, and the current MCP error contract.
- [ ] If an isolated ansible-core environment is available, run the existing
  deterministic integration selection from `CONTRIBUTING.md`. Report an
  unavailable prerequisite honestly; do not change dependencies or CI to hide it.
- [ ] Live Red Hat testing is optional, separately reported, and not a gate.
  Do not initiate OAuth or borrow the user's stored client credentials.
  Existing direct-MCP landing-page tests may still return 401; Phase 1 does
  not repair or remove them. A passing mocked test is not proof of live
  public-HTML reachability.
- [ ] Review architecture, security, error taxonomy, and documentation accuracy.
  Do not report independent review unless one was actually performed.
- [ ] Suggested future commit boundaries: (1) tested 401 fallback + safe errors,
  (2) public-contract/search regression coverage, (3) migration documentation.
  Follow signing/hooks and use `Assisted-by: LLM`; never commit a knowingly
  failing test-only state. Check effective worktree/branch before each commit.
- [ ] With implementation approval, publish one scoped PR for #300, linking
  this plan and the merged spec. No auto-merge, merge, tag, release, or version
  bump without separate approval. Keep #301 open.

## Deferred work and fresh-session handoff

The AAP manifest-rebuild investigation (spec R3) remains a prerequisite for
**#301**, not #300. `scripts/build_aap_manifests.py` still depends on authenticated
landing-page JSON through the nested client. An exported-data or public-HTTP
replacement needs its own verified design before removal.

Also deferred: nested OAuth/PKCE, bearer-token injection, challenged-403 and
structured `needs_auth` support, raw-GitHub/host allowlist changes, broad
redirect/network hardening, token-budget refactoring, new caching/retry behavior,
and removal of `SharedState.redhat_client` or the endpoint config.

**Resume instruction:** Read issue #300, the merged decision spec, this plan,
and current repo guidance; check for changes since `654908f`; create an isolated
implementation worktree; start Task 1. Do not assume the plan is committed or
tests have been run. This planning session stops here with no implementation.
