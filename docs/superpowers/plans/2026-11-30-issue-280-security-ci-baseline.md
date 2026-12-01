# Security and CI baseline hardening (#280)

## Goal and approval boundary

Prepare one PR from `fix/280-security-ci-baseline`, based on `origin/main`,
in an isolated linked worktree. Keep changes separated into small signed
commits with `Assisted-by: LLM`. Do not merge, enable auto-merge, tag, bump the
application version, publish, or release. Human verification is mandatory.

The existing Dependabot branches/PRs remain untouched. This PR incorporates
their action-pin updates and documents the overlap rather than merging them.

## Assessment

- Baseline: v0.11.1, Python >=3.10, FastMCP >=4.1.4,<4.2.
- Scope: medium/large maintenance batch with independent, testable seams.
- Forge/base/push: GitHub, origin/origin, canonical
  `leogallego/ansible-know-mcp`; use SSH transport overrides without changing
  the saved remote configuration.
- Maintainer push exception: the authenticated GitHub account is `leogallego`,
  the canonical repository owner. This uses git-worktree's explicitly allowed
  same-base/push maintainer workflow; CONTRIBUTING's fork-only instructions
  apply to external contributors. No peer branch or default branch is pushed.
- Apply git-pipeline, git-review, pep8-review, try-except, tighten-types, and
  contract-docstrings guidance. Property/mutation testing is not a prerequisite
  and introduces no new tooling in this batch.
- Architecture: preserve existing layers, TypedDict public results, sanitized
  domain errors, fail-closed transport detection, and executor-dispatched I/O.
- New findings: #281 (CI signal/layout), #282 (token budgets), #283 (RTD
  artifacts), #285 (canonical sensitive-directory checks on macOS).
  Existing runtime issues: #263, #233, #275.

## Ordered implementation

### 1. Publishing security patch

- `.github/workflows/publish.yml`: pin pypa/gh-action-pypi-publish 1.14.3
  to its verified upstream commit, as in #257. Preserve the recently added
  package-metadata privacy guard.
- Validate the advisory's affected/patched ranges and inspect the minimal diff.
- Commit separately before any other implementation change.

### 2. Fix documented E2E failures before strengthening CI

- Local baseline: 4 failed, 1177 passed, 88 skipped; lint clean. The four
  failures share #285: macOS resolves `/etc` to `/private/etc`, while the
  denylist is not canonicalized. Fix only `validation.py` and focused tests
  by resolving both sides and using path containment; preserve allowed temp
  directories and sibling names. No system-file writes in new regression tests.
- `src/ansible_know/docs.py`, `tests/test_docs.py`: use the existing Foundation
  token estimator when upstream token counts are missing, invalid, zero, or
  negative. Enforce limits before truncation. Validate legacy cached counts
  without making mutated shared cache entries observable to other callers.
- `src/ansible_know/text_utils.py`, `tests/test_text_utils.py`: normalize
  fragment/relative/absolute heading permalink artifacts and bare heading link
  glyphs while preserving ordinary links and paragraph symbols in prose.
- `tests/integration/test_mcp_e2e.py`: assert actual Unicode, use the supported
  kebab-case layout, and eliminate conditional filesystem assertions that
  accidentally pass without checking generated content. Live success tests
  must reject error payloads and require nonempty title/content before checking
  artifacts; a failed Galaxy lookup must not count as a passing fallback test.
- Test cold/warm token limits, malformed headers, exact threshold boundaries,
  preserved valid counts, and artifact-cleaning counterexamples.
- Commit documentation bugs and stale integration tests in separate logical
  increments. Do not change MCP error flags (#276 remains separate).

### 3. Make CI honest without treating upstream outages as local regressions

- `pyproject.toml`, integration test modules: identify live-network tests
  explicitly with a marker; keep deterministic in-memory MCP/ansible-doc checks
  separate. Isolate config, caches, and generated files in test temp dirs.
- `.github/workflows/ci.yml`: preserve the four required Python matrix checks
  and the deterministic integration job; expose live-network tests as a
  separately named advisory job with no step-level swallowing of pytest errors.
- Save JUnit results as short-retention artifacts and write a clear job summary
  for failed/missing results. Pin any added artifact action by verified SHA.
- Add focused tests for CI selection/reporting behavior. Keep live response
  failures visible in the PR report even when the advisory job is non-gating.

### 4. Runtime safety, without architectural refactoring

- #263: `server.py`, `tests/test_server.py`, README and service contracts:
  `galaxy://installed` never returns a cross-handle union. Proven-local reads
  use only the existing default workspace; HTTP/unknown transport reads return
  an empty listing because resources have no handle argument. Do not create
  state on read. Dispatch collection listing I/O through the executor.
- #233: `galaxy.py`, `galaxy_v1.py` and shared `tests/test_galaxy_auth.py`: reject
  non-HTTPS auth URLs before any token POST, regardless of certificate flags.
  Disable automatic redirects for credential exchange so a redirect cannot
  forward the token to an HTTP endpoint or another origin. No HTTP escape hatch.
- #275: `server.py`, server tests and docs: make collection-manifest inspection
  compute a fresh overview without loading a shared user-project MANIFEST or
  writing to the skills directory. Explicit skill-generation/package paths
  continue to persist their artifacts. Prefer this small, correct behavior to
  introducing a second cache with ambiguous session/version/skill-file keys.
- Keep lifecycle cleanup #269 and broad exception refactoring #195 separate.
- Commit each runtime issue independently with its regression coverage.

### 5. Routine action pins and follow-up tracking

- CI/publish: verify and pin setup-uv 10.4.0 (#272).
- Manifest workflow: verify and pin setup-python 7.1.0 (#259).
- Pages: verify and pin deploy-pages 5.0.1 (#252).
- Document existing bot PR overlap; do not close or merge those PRs.
- Record manifest-builder 429 resilience as a focused follow-up related to
  #118/#169, ahead of #159 (filed as #284). Current generator success does not
  prove resilience.
- Track #253's maintainer-approval gate explicitly; do not approve its runs or
  weaken repository protections as an incidental pipeline change.

## Verification and review

1. Before edits: isolated `uv sync --frozen --extra dev --extra build` on
   Python 3.13; full unit baseline and lint. Install ansible-core only into
   this worktree's ignored environment for integration checks.
2. Add regressions that fail on the baseline, then fix the targeted behavior.
3. Per logical commit: focused tests and lint; final:
   `uv run pytest tests/ -v`, `uv run ruff check src/ tests/`,
   deterministic integration and separately reported live integration.
4. Check Python 3.10 compatibility in CI; do not adopt >=3.11 syntax/APIs.
5. Plan review before implementation; final architecture, code quality,
   security, and skill-compliance review. Fix critical findings and justify or
   track remaining warnings; retain known-baseline versus new-failure evidence.
6. Update CHANGELOG Unreleased and issue progress with commits/test results.
7. Verify effective pwd/branch before every commit and push. Use an SSH-signed
   commit; do not disable signing or hooks.
8. Open one PR to main, post review/test summary and issue links, and stop at
   the human approval gate. No release workflow execution.

## Deferred scope

FastMCP/Python-floor/httpx migration; public deployment; new features; broad
server/type refactors; search caching/ranking; output schemas/MCP error flags;
general manifest-builder concurrency; mutation testing; edits to repository
rules/approval policy. No data/config migration is needed.

## Plan review

Independent review: no critical findings. Addressed both warnings:
documented the verified repository-owner maintainer push path, and expanded
E2E assertions so upstream error payloads cannot satisfy success tests.
The local #285 baseline blocker is included as a narrowly scoped addition.

## Execution record

- [x] Isolated native worktree and named feature branch; primary checkout clean.
- [x] Security action patch: `6bc2d5f`, verified signed upstream tag.
- [x] Platform validation baseline: `6ca590b` (#285).
- [x] Token limits/cache regressions: `188845a` (#282).
- [x] RTD heading cleanup/preservation: `00b2dae` (#283).
- [x] Deterministic/advisory CI split: `e4969be` (#281).
- [x] Resource disclosure fix and real HTTP regression: `76135e1` (#263).
- [x] Both SSO clients hardened: `fe5e58d` (#233).
- [x] Read-only overview and stale-cache regression: `66ddc33` (#275).
- [x] Routine verified action SHA updates: `ead7476`.
- [x] Live fixture drift exposed by stronger checks: `bc2bdf0`.
- [x] Independent-review follow-up: `ddff798`; all four warnings and the JUnit
  robustness note addressed, with a clean targeted re-review.
- [x] Manifest resiliency follow-up filed as #284; #253's approval gate remains
  explicitly manual. Existing Dependabot PRs retain their original branches.

Verification on the post-review source:

- Python 3.13 and Python 3.10: each **1271 passed, 88 skipped** (skipped
  integration/optional coverage remains opt-in).
- Required deterministic selection: **38 passed, 1 skipped** (no available
  local role), including real two-client HTTP isolation. The known #268
  Pydantic union serialization warning remains a separate issue.
- CI reporting/selection/false-positive regression tests: **22 passed**.
- Live selection after correcting the stale fixture and supplying this
  macOS Python's installed certifi CA bundle: **35 passed**. Initial failures
  are recorded in #281 rather than erased; no TLS verification was disabled.
  A final rerun after assertion-review changes is recorded in the PR report.
- Ruff (source, tests, new reporting CLI) and `git diff --check`: clean.
- Local wheel/sdist build succeeds; wheel metadata contains no author or
  maintainer email and version remains **0.11.1**.
- Independent runtime architecture/security review: clean, no findings.
- Independent CI/Python/skill review: four warnings fixed; re-review clean.

Remaining gate: publish the reviewed PR and its CI evidence, then wait for
explicit human verification and merge authorization. No merge/release/tag,
approval-policy changes, or primary-checkout edits were performed.

## External-review remediation (same PR, before merge)

The user requested fixes on PR #286 after independent verification of head
2349f28. Preserve the separate verification worktree unchanged; implement on
the existing feature branch with one focused signed commit per finding.

1. **F1 — transport detection:** accept only the dependency's exact documented
   no-request RuntimeError. Other RuntimeErrors fail closed. Add direct detector
   and guarded-resource regressions; do not change transport or MCP APIs.
2. **F2 — retained helpers:** no runtime defect was established. Retain the
   exported cache reader and public state property for compatibility, explain
   their non-server use, and remove obsolete no-op cache mocks from server
   tests. Removing public APIs without a deprecation policy is not advised.
3. **F3 — Markdown:** support the CommonMark 0–3-space ATX indentation range
   in cleanup and title extraction. Test 1/2/3-space cases, preserve fenced and
   four-space-indented code, and retain idempotence/content counterexamples.
4. **F4 — deterministic test boundary:** add an allowlist around subprocess.run
   in the unmarked MCP client fixture: only the resolved real ansible-doc
   executable, without shell execution, is allowed. Reject other invocations
   before spawning and record attempts for teardown assertion even if the
   application catches the error. Network-marked tests keep real installations.
   This is a test guard for current call sites, not an OS-level network sandbox.
5. **JUnit aggregate totals:** validate testsuites aggregate counts as well as
   individual testsuite counts, including nested suites, malformed/negative
   values, and actual pytest-report compatibility.
6. Regression-first tests, full tests/lint (including scripts), Python 3.10
   compatibility, deterministic integration and independent review. Update
   existing issue/PR trails and push only this branch, then verify hosted CI.

No new feature, public API removal, OS-level network-isolation infrastructure,
version bump, merge, tag, release, or auto-merge. Those first two retained
limitations are intentional compatibility/scope decisions, not postponed
fixes for a demonstrated production defect.

Plan review found no critical issues. Its warnings are included in execution:
F3 selects titles outside code and preserves leading code indentation/fenced
preambles on repeated cleanup; F4 rejects executable overrides and unsupported
argv forms, tolerates missing ansible-doc in dev-only unit environments, and
reports blocked process attempts even if the HTTP assertion also fails.
Add handle-resolution coverage for F1 and correct the stale server-call table
for F2. JUnit aggregate validation compares each container to descendant cases,
not overlapping sums of nested containers.

Remediation commits and results:

- F1: `5c8008b`, seven failing regressions reproduced before the fix.
- F2: `8a95ac6`, obsolete mocks removed, contract table corrected, public
  helper compatibility retained; no API-removal follow-up is required.
- F3: `1a476bb`, 25 failing regression cases reproduced before the fix,
  including code-aware title selection and repeated-cleanup preservation.
- F4: `a741dc1`, six failing subprocess regressions reproduced before the
  guard; explicit override, absent-executable, mixed-violation and live-path
  coverage also passes.
- JUnit aggregate checks: `1e732b7`, six aggregate-only regressions reproduced
  before the fix, plus valid nested-report coverage.
- Full local tests on Python 3.10 and 3.13: each **1330 passed, 88 skipped**.
- Deterministic integration: **38 passed, 1 skipped, 25 deselected**; the known
  #268 warning remains separate. Ruff (including all scripts) and diff checks
  are clean. Independent remediation review and hosted final-head CI results
  are recorded on PR #286.

The fixes above are included in this PR, not deferred. Intentional boundaries:
retain public helpers rather than remove APIs without deprecation, and use
current-call-site test guards rather than build a cross-platform OS sandbox.
Neither boundary leaves a demonstrated production defect unfixed.

Independent remediation review follow-ups are complete:

- `4f4b591` makes executable-identity rejection tests independent of whether
  ansible-core is installed. The ansible-free Python 3.10 environment passes
  all guard tests; targeted re-review is clean.
- `0337692` handles the two additional F3 preservation warnings: DOCTYPE text
  inside code and mixed space/tab code indentation. All six new regression
  probes failed before the fix and pass afterward; targeted re-review and
  architecture verdict are clean.
- CI/report regression tests: **42 passed**. Local live fetch smoke tests:
  **6 passed**, with TLS verification enabled and the installed CA bundle.
- No verified defect from this review remains deferred. Hosted CI must run on
  the updated PR head; the old 2349f28 CI result is historical, not approval
  for the new commits. Human verification and explicit authorization are still
  required before any merge or release.
