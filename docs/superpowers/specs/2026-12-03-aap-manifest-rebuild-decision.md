# Decision memo: AAP manifest rebuild path before removing the nested MCP client (#301)

**Date:** 2026-12-03
**Status:** Recommendation only — research prerequisite for #301; no implementation in this change
**Relates to:**

- #301 — removal of the nested Red Hat Documentation MCP client (target 0.15/0.16)
- #300 / PR [#305](https://github.com/leogallego/ansible-know-mcp/pull/305) — Phase 1 hybrid fallback (merged)
- Decision spec: `docs/superpowers/specs/2026-12-01-redhat-docs-ga-decision.md`
  (risk **R3**: "Manifest rebuild pipeline … Must be resolved *before* removal, not after")

This memo resolves the R3 open question to the extent possible without live
access to `docs.redhat.com`, pins the dependency precisely, and defines a
one-time verification checklist for a network-capable runtime.

---

## 1. What the rebuild actually needs (verified against main at `acebd8b`)

`scripts/build_aap_manifests.py` regenerates the three shipped AAP manifests
(`src/ansible_know/data/aap_{25,26,27}_manifest.json`). Its dependency on the
nested `RedHatDocsClient` is **exactly one call per version**:

```
client.fetch("https://docs.redhat.com/en/documentation/"
             "red_hat_ansible_automation_platform/{2.5|2.6|2.7}")
```

The MCP `redhat_docs_fetch` tool returns **structured JSON** for landing
pages (`_parse_landing_json`), and `_build_manifest_entries` reads:

- `landing["product"]`, `landing["version"]` (logged only)
- `landing["categoryTitles"][category]["titles"][]` with
  `{name, description, url}` — the entire entry source

Everything else the script does is already **public-HTTP based** and
unaffected by client removal:

| Script stage | Transport | Affected by #301? |
|---|---|---|
| Landing-page fetch (×3) | nested MCP client | **Yes — the only blocker** |
| URL canonicalization (`_canonicalize_entries`) | public HTTP GET + title check | No |
| Soft-404 detection, `/html/` rewrite candidates | local helpers | No |

Two secondary coupling points that #301 must also handle:

1. The script imports **private helpers** from `redhat_docs.py`:
   `_alternate_redhat_doc_url` and `_html_looks_soft_404`. Removal must
   either keep those helpers (they serve `fetch_redhat_doc_http`, which
   #301 retains anyway) or relocate them; they are not part of the
   deleted client surface.
2. `RedHatDocsClient()` is constructed with no arguments in `main()` —
   the script never sets credentials, so it has been broken live (401)
   since the GA endpoint began enforcing OAuth, independent of #301.

**Consequence:** the rebuild replacement only needs to reproduce the
*landing-page guide list* (category → name/description/url). It does not
need document content, search, or anything else the MCP server offers.

## 2. Constraints

- Build-time only: manifests are shipped artifacts; rebuilds are needed
  when AAP versions change (roughly twice a year historically), not per release.
- No credentials in CI or scripts (policy established in #300): the
  replacement must not require OAuth tokens, browser SSO, or secret stores.
- The research runtime for this memo received **HTTP 403** from
  `docs.redhat.com` (datacenter egress — the same edge recorded in the
  spec as R1). Live probes therefore remain open items, listed in §5.
- The GA MCP server's documented surface is **search + fetch returning
  markdown** (per its "Get started" documentation). No structured
  landing-JSON tool is documented.

## 3. Options assessed

### Option A — Public non-MCP source of the landing data (preferred if verified)

The SPA at `docs.redhat.com` renders the same category/guide list the MCP
landing JSON exposes. Candidates to verify (one-time, from a
non-blocked runtime):

1. The landing HTML embeds the data (inline JSON state / `<script>` blob)
   — parse it at build time.
2. A public JSON/XHR endpoint serves it (the SPA must fetch it from
   somewhere) — call it directly.
3. Sitemap/robots-declared structure provides the guide list (weaker:
   loses categories/descriptions).

**Pros:** no auth, automatable, keeps the script's public-HTTP posture,
small diff (replace `client.fetch(landing)` + `_parse_landing_json` with
the public fetch/parse). **Cons:** undocumented upstream shape —
verification and a regression fixture are mandatory before implementation
(same bar the plan set for structured `needs_auth` support). Must respect
the site's usage terms; keep request volume trivial (3 fetches per build).

**Verdict:** *preferred* — **verified** on 2026-12-03 (see §6): the
landing HTML embeds `categoryTitles` for all three AAP versions,
reachable anonymously in a real browser. Implementation is pinned to a
**browser-saved page** workflow (below); TLS impersonation is rejected.

### Option B — One-time export via the GA server through an authenticated client

Regenerate manifests manually by having the GA server fetch each landing
page in a signed-in client, then transform the markdown (or whatever the
fetch tool returns) into manifest entries.

**Pros:** works today for a human with a Red Hat SSO; no code dependency
on the nested client. **Cons:** not automatable (SSO is interactive);
markdown → `{name, description, url}` mapping is lossy and unverified —
the GA server may not even expose landing-page JSON through its fetch
tool; per-build manual effort with no CI story.

**Verdict:** *fallback* — acceptable as a documented manual regeneration
path, not as the automated rebuild.

### Option C — Freeze-and-retire

Declare the shipped manifests static (they already are): document the
update procedure in the README/scripts directory, delete
`build_aap_manifests.py` in #301, and only revive a rebuild path if a new
AAP version actually ships.

**Pros:** zero new code, unblocks #301 unconditionally. **Cons:** next
AAP version (2.8) would need ad-hoc regeneration; entry metadata
(categories, summaries) would be reconstructed by hand or via Option B.

**Verdict:** *safe floor*. If Option A's verification fails, this is the
recommended end state, with Option B documented as the manual procedure.

### Option D — Authenticated proxy through the nested client (transition only)

Run the script with `ANSIBLE_KNOW_REDHAT_DOCS_MCP_URL` pointing at an
authed proxy during the deprecation window (spec §5, removal release,
option (a)).

**Verdict:** *rejected as an end state* — it keeps the credential
handling #300 rejected, and the endpoint's OAuth makes it impractical
anyway. Mentioned only for completeness.

## 4. Decision (pinned 2026-12-03, after §6 verification)

**Option A with a browser-saved-page workflow.** #301 implements the
rebuild as follows:

1. **Data acquisition — human saves the page.** A maintainer opens each
   AAP landing page (`2.5`, `2.6`, `2.7`) in any signed-out browser and
   uses "Save Page As" (complete/HTML-only) into a scratch directory.
   The script accepts saved-HTML file paths instead of fetching.
   Rationale: zero new dependencies, zero bot-protection fighting,
   immune to Akamai fingerprint changes, and the rebuild runs ~2×/year
   by a developer — automation buys almost nothing. The know-mcp
   **server never opens or embeds a browser**; this is a maintainer-run
   build step only.
2. **Parsing.** The script parses the SvelteKit **devalue**-serialized
   state (`categoryTitles` tree with `{name, description, weight, url}`
   entries) from the saved HTML. A small devalue parser is added with a
   fixture built from one real saved page; round-trip fidelity is
   verified against the current shipped manifests before switching all
   three.
3. **Rejected alternative — TLS/browser impersonation** (curl-impersonate,
   UA spoofing): fragile against an actively fingerprinting CDN; not
   acceptable for a repo whose posture is "no bot-fighting".
4. **Optional dev-only alternative — headless Playwright** in the dev
   dependency group, only if the maintainer later wants full scripting.
   Not part of #301's initial scope.
5. **If the devalue shape ever proves unstable**, fall back to Option C
   (freeze-and-retire, manual regeneration via saved pages + hand
   edits) — no other change to this plan.
6. Either way, #301 must also: keep or relocate
   `_alternate_redhat_doc_url` / `_html_looks_soft_404`, drop
   `SharedState.redhat_client` + lifespan wiring, remove
   `ANSIBLE_KNOW_REDHAT_DOCS_MCP_URL` (with the one-release set-env
   warning the spec already specifies), and delete the MCP-session tests
   and the live integration suite's MCP section.

## 5. Open verification checklist (one-time, network-capable runtime)

Run and record output in a follow-up comment on #301 (or amend this memo):

1. `curl -sS -o /tmp/aap27.html -w '%{http_code}' -A ansible-know-mcp-research`
   `https://docs.redhat.com/en/documentation/red_hat_ansible_automation_platform/2.7`
   — confirm 200 vs. 403 from the probing runtime.
2. Inspect `/tmp/aap27.html` for embedded JSON containing
   `categoryTitles` (or equivalent category/guide structures) and note
   the exact element/shape.
3. If not embedded, inspect the page's script/network references for a
   JSON endpoint (DevTools network tab on a normal browser session is the
   most reliable way); record the endpoint URL, method, and response shape.
4. Repeat the winning probe for 2.5 and 2.6 — confirm the same source
   serves all three versions.
5. Check `https://docs.redhat.com/robots.txt` for applicable crawl rules
   for the chosen endpoint/path.
6. Confirm whether `redhat_docs_fetch` via the **GA server** (in a
   signed-in client) returns usable structure for landing pages
   (informs Option B's viability) — optional, requires human SSO.
7. Record results, then implement per §4.

Items 1–5 are unauthenticated and carry no credential-handling risk;
item 6 is optional and manual.

## 6. Verification results (recorded 2026-12-03, desktop browser + curl, residential network)

Checklist items 1–4 were executed from a residential macOS runtime using
(1) plain `curl` with a browser user-agent and (2) a real Chromium browser
(no sign-in). Results:

| # | Probe | Result |
|---|---|---|
| 1 | `curl` (browser UA) → landing page | **403** — Akamai bot protection (`errors.edgesuite.net` Access Denied); `robots.txt` also 403 to curl |
| 1b | Real Chromium, anonymous, same URL | **200** — page renders fully without any sign-in |
| 2 | Embedded data in served HTML | **`categoryTitles` present** in every version's landing HTML, as SvelteKit devalue-serialized state alongside `toc`, `breadcrumbs`, `pageDescription`; entry objects carry `{name, description, weight, url, translations}` and categories carry ordered title lists — structurally equivalent to what `_parse_landing_json` consumed |
| 3 | Clean JSON endpoint | SvelteKit's `/{version}/__data.json` convention exists but is **also Akamai-blocked to non-browser clients**; no unauthenticated plain-HTTP JSON source found |
| 4 | Same source for all three versions | **Confirmed** — 2.5, 2.6, and 2.7 landing pages all embed `categoryTitles` (verified in-browser) |
| 5 | robots.txt crawl rules | Unverifiable via curl (403); no crawl-rule basis found to distinguish browser from script access |
| 6 | GA-server landing-page fetch (Option B viability) | Not exercised (requires interactive SSO) — remains open |

**Interpretation — Option A is confirmed at the content level, with one
operational constraint:** the landing data is publicly available
anonymously, but Akamai's bot management (TLS fingerprinting) rejects
plain-HTTP clients — including from a residential IP with a browser
user-agent. Consequences for implementation:

- The rebuild fetch must execute in a **real browser context** (e.g.
  Playwright at build time) or from a page saved by a human browser
  session; `httpx`-style fetching will not work.
- This is acceptable: the rebuild is build-time-only, run rarely
  (~2×/year), by a developer — not in CI, not at runtime.
- Note for Track 1 (runtime fallback, #300): the same Akamai blocking
  means the runtime public-HTML fallback may 403 from some networks even
  with a browser-like UA. That path already degrades gracefully into GA
  guidance; this memo does not change it.
- Parser implication: the embedded state is SvelteKit **devalue** format
  (index-based), not plain JSON. The #301 implementation needs a small
  devalue parser (or a fixture captured via Playwright's DOM access) —
  verify round-trip fidelity against one version before switching all
  three.

**Net effect on the recommendation (§4):** Option A is confirmed, with
the workflow pinned to **browser-saved pages** (§4.1) — the server never
runs or embeds a browser, and no bot-protection impersonation is
attempted. Option C remains the fallback if the devalue shape proves
unstable.

## 7. Open questions

- **Q1:** Does the public landing source distinguish AAP versions the way
  `categoryTitles` does, or merge them? Affects the parser's shape.
- **Q2:** Rate limiting / bot protection on the public endpoint — the
  script's 3-fetch volume is trivial, but verification should record any
  CDN interstitial behavior (the soft-404/SPA guards already in the repo
  may need a build-time equivalent).
- **Q3:** Should the manifests eventually move to a build-time
  `manifest_builder.py` source (like ansible-core) instead of a
  Red-Hat-site scraper? Out of scope for #301; noted for direction.
- **Q4:** If Option C is chosen, should the frozen manifests gain a
  `generated` staleness note surfaced by `search_docs`? Not planned;
  flagging for the #301 PR review.
