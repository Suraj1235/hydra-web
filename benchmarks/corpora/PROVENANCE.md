# benchmarks/corpora — schema, legality gate, and honest live-row policy

Task 20 §7.2/§7.3 scaffold. This directory holds **target manifests** for the
eventual live competitive benchmark run. Nothing in this directory is a
measured benchmark result. The actual live run stays **owner-gated**
(LLM keys, self-hosted Firecrawl, Lightpanda, Docker, USD budget) and
`competitive_evidence` stays `false` until the owner runs it — see
`benchmarks/harness/runner.py::build_live_readiness_report` /
`build_category_gate_report` (Track C).

## Files

| File | Rows | target_mode composition |
|---|---|---|
| `fixtures-50.json` | 50 (exact) | 100% `self_hosted` / `snapshot` — **zero live** |
| `public-200.json` | 30 (representative subset; `target_row_count: 200`) | self/snapshot majority + 2 documented live rows |
| `validation-500.json` | 30 (representative subset; `target_row_count: 500`) | self/snapshot majority + 2 documented live rows |
| `goal-only-100.json` | 32 (representative subset; `target_row_count: 100`) | 100% `self_hosted` — **zero live** (goal-only destination resolution against a real third party is the deferred live run, out of scope here) |
| `sites.json` | 19 sites | the target registry every row's `site.site_id` resolves against |

`public-200.json` / `validation-500.json` are **not** 200/500 fabricated
real-site rows. They are the same row schema as `fixtures-50.json`, populated
with a small, honest, representative set of rows (`status:
"representative_subset"`, `current_row_count` < `target_row_count`), plus an
`expansion_plan` string describing how they grow. Inventing 200/500 rows
that look like real measured sites — without ever having verified robots.txt,
license, or actually running anything — would be exactly the fabrication this
task explicitly forbids.

## Row schema

```jsonc
{
  "id": "fx-sapi-01",
  "site": {
    "site_id": "refapp-local",       // must resolve in sites.json
    "target_ref": "refapp",          // docker-compose service name, "refapp", or an external domain
    "base_url_env": "BENCH_REFAPP_URL"
  },
  "task": {
    // category enum (existing values first, unchanged; Task 7 added everything
    // from "download" onward): structured_api | static | spa | auth | anti_bot |
    // extraction | crawl | mcp | download | dialog | infinite_scroll | form |
    // navigation | consequential_action | network_failure | rate_limit |
    // cancellation | browser_crash | prompt_injection | feeds | drift | search |
    // comparison | aggregation | cross_site | mfa | session_reuse |
    // clean_install | embedded_state | graphql | goal_only_resolution |
    // explicit_target | stale_memory | deleted_endpoint | changed_schema
    "category": "structured_api",
    "prompt": "...",                 // verbatim prompt template ({target_url} substituted by the harness)
    "verifier_ref": "RequestLogVerifier",  // benchmarks.harness.verifiers name, or null
    "evaluator": "score_list_products"     // benchmarks.harness.tasks.score_* name, or null
  },
  "target_mode": "self_hosted",      // self_hosted | snapshot | live
  "provenance": {
    "captured_at": "2026-07-13T00:00:00Z",
    "source_url": "http://127.0.0.1:8082/openapi.json",
    "sha256": "<hex>",
    "license": "internal-fixture",
    "robots_ok": true
  }
}
```

`sites.json` entries use the same `target_mode` + `provenance` shape, plus
`categories: [...]` (the set of task categories that site is used for) instead
of a nested `task` object.

## Legality gate (`tests/test_corpus_legality.py`)

Three rules, enforced as a **real** gate (TDD: crafted illegal rows are
asserted to fail before the shipped corpora are asserted to pass):

1. **Live rows need verified robots compliance.** Any row/site with
   `target_mode == "live"` must have `provenance.robots_ok is True` (an
   actual bool, not a truthy string). Missing the key, `false`, or a
   non-bool value all fail.
2. **Auth / anti-bot rows stay on our own infrastructure.** Any row/site
   whose category (or `categories` list, for `sites.json`) includes `"auth"`
   or `"anti_bot"` must be `target_mode == "self_hosted"`. Credential and
   bot-evasion tasks are only ever exercised against our **own** honeypot
   (`anti-bot-service`) and our **own** auth stack
   (`auth-service`/`dashboard`) — never a real third-party site.
3. **Provenance must be complete.** Every row/site must carry all five
   fields — `captured_at`, `source_url`, `sha256`, `license`, `robots_ok` —
   non-empty (and `robots_ok` a real bool).

Additional cross-checks the test module also runs (not part of the "three
rules" above, but load-bearing for corpus integrity):

- every row's `site.site_id` must resolve to a real `sites.json` entry;
- a row's `target_mode` must match its site's registered `target_mode`
  (catches drift between `sites.json` and a corpus file);
- `fixtures-50.json` must have exactly 50 rows and **zero** live rows;
- `public-200.json` / `validation-500.json` must be flagged
  `status: "representative_subset"` with `current_row_count <
  target_row_count` and a populated `expansion_plan` — they can never
  silently claim to already be the full corpus;
- no row may carry a result-shaped key (`pass`, `success`, `score`,
  `latency_s`, `measured_result`) — that would make a manifest row look like
  a fabricated measured outcome.

Run: `python -m pytest tests/test_corpus_legality.py -n auto -q`.

## Honest live-row policy

`fixtures-50.json` is 100% `self_hosted`/`snapshot` so it can run fully
offline, hermetically, with **no owner sign-off and no USD cost** — the
suite the harness runs by default.

`public-200.json` and `validation-500.json` each carry **two** real
live-minority rows, chosen and verified at corpus-authoring time
(2026-07-13):

| site_id | URL | Why it's low-risk | robots.txt verification |
|---|---|---|---|
| `example-com` | `https://example.com/` | IANA-reserved domain, explicitly published "for use in documentation examples without needing permission"; single static page, no dynamic state, no PII. | `GET /robots.txt` → `404` (no robots.txt on the domain = no restriction under the standard interpretation). Verified live at authoring time. |
| `httpbin-org` | `https://httpbin.org/json` | Public HTTP request/response testing service, explicitly built to be hit programmatically by tooling. | `GET /robots.txt` → `User-agent: * / Disallow: /deny` — only `/deny` is restricted; `/json` is unrestricted. Verified live at authoring time. |

Both rows' `provenance.sha256` are **real** sha256 hashes of the **actual
bytes fetched** during authoring (transcript below), not fabricated
placeholders. That said:

- **This is not a live benchmark run.** No adapter was invoked, no task was
  scored, nothing here is a measured result — it is corpus provenance for a
  manifest row.
- **Content drifts.** The owner MUST re-fetch and re-verify robots.txt /
  rate limits / content hash for both rows immediately before any real live
  run — a stale hash from corpus-authoring time is not a substitute for a
  pre-flight check.
- **No further live rows may be added without the same discipline**: a real
  robots.txt fetch, an explicit license/ToS note, and a real content hash —
  never a copy-pasted or invented hash. This is exactly what
  `test_corpus_legality.py::test_illegal_live_row_missing_robots_ok_fails`
  (and its siblings) exist to catch if that discipline slips.

### Fetch transcript (2026-07-13, for the two live rows above)

```
$ curl -s -m 8 -o /dev/null -w "%{http_code}\n" https://example.com/robots.txt
404
$ curl -s -m 8 -I https://example.com/
HTTP/1.1 200 OK
Content-Type: text/html
Server: cloudflare

$ curl -s -m 8 https://httpbin.org/robots.txt
User-agent: *
Disallow: /deny
$ curl -s -m 8 -I https://httpbin.org/json
HTTP/1.1 200 OK
Content-Type: application/json
```

## Expansion plan (public-200 → 200 rows, validation-500 → 500 rows)

1. **Self-hosted/snapshot rows** (the vast majority of the eventual corpus)
   can be added at any time with no owner gate: more prompt variations
   against the existing `refapp`/docker-compose targets, more category
   coverage, more drift/edge-case variants. This is pure scaffolding work.
2. **Additional live rows** require, per row, before merge:
   - a real `curl <url>/robots.txt` fetch (not assumed/guessed),
   - an explicit license/ToS note justifying the fetch is permitted,
   - a real sha256 of the actually-fetched content at
     `provenance.captured_at`,
   - confirmation the row's category is never `auth` or `anti_bot`
     (`test_corpus_legality.py` enforces this structurally, but the
     reviewing human should also sanity-check the category is genuinely
     appropriate for a live third party — e.g. never a form-submission or
     account-creation task against a real site).
3. Before any owner actually runs `public-200`/`validation-500` live, the
   budget-preflight step (owner-gated; see the Task 20 runner-side work) must
   print the per-suite USD estimate and block on `budget_exhausted` — this
   corpus directory only supplies the *targets*, not the run authorization.

## goal-only-100 conventions (Task 7)

`benchmarks/corpora/goal-only-100.json` adds a per-row `"goal_only": true`
field (see the "Row schema" jsonc example above -- not shown there for
brevity since it is specific to this one corpus). When `goal_only` is
`true`:

- `task.prompt` must NOT name the destination: no `http://`/`https://`
  literal, and no occurrence of `site.target_ref`'s literal string. The
  point of a goal-only row is that
  `hydra_aci.runtime.target_resolver.TargetResolver` (not the prompt text)
  must resolve the destination via `HydraSDK.run(goal=prompt, target=None)`.
- `tests/test_corpus_legality.py::check_goal_only_row_legal` enforces this
  structurally (TDD: a crafted row embedding a URL/target_ref is asserted to
  fail before the shipped corpus is asserted to pass) -- it is a genuinely
  new rule the pre-existing three-rule gate did not cover, additive, and
  never relaxes the other rules.
- `goal_only: false` (or the field omitted) rows are the deliberate
  contrast case: `explicit_target`-category rows that DO carry
  `{target_url}` in the prompt, proving the corpus covers both paths.

See `benchmarks/targets/README.md` for the full owned-target roster
`goal-only-100.json` draws its `site_id`s from (nine new self_hosted
services plus the six original ones and the `drift-schema-service`
reuse of `refapp-local`'s own `/api/v2/products` drift endpoint).

## cross_site row convention (Task 7)

The row schema is one-site-per-row (`row.site` is a single object). A
`cross_site` category row therefore anchors its `site`/`provenance` fields
to only ONE of the two sites involved; the SECOND site is named inline in
`task.prompt` in plain English (never as a raw URL for `goal_only:true`
rows). This is a documented convention, not a silent schema extension --
future work that wants a first-class multi-site row shape should introduce
it as an explicit, additive schema version bump rather than overloading
`task.prompt`.

## Docker target services (spec only)

`benchmarks/targets/docker-compose.yml` and the new
`benchmarks/targets/Dockerfile.bench` describe buildable specs for the
self-hosted services referenced by `sites.json`
(`static-site`, `api-service`, `auth-service`, `dashboard`,
`static-site-drift`, `anti-bot-service`, and Task 7's nine new services:
`mcp-fixture-app`, `download-service`, `interactive-app`,
`consequential-service`, `chaos-service`, `injection-service`,
`feed-service`, `graphql-service` -- see
`benchmarks/targets/README.md` for the full roster and deterministic
markers). All `image:`/`build:` fields remain `[TODO]` stubs — building/
running them is entirely **owner-gated** (requires Docker) and no test in
this repo requires the stack to be up. `tests/test_corpus_legality.py`
validates the corpora JSON only; it never shells out to Docker.
