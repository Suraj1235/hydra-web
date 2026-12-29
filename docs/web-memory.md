# Web Memory (H8): Freshness, Read-Time Replay, Tenancy, Migrations

This page covers the durability and safety architecture underneath H8 —
*how* a stored web-memory record is kept honest over time. For *what* gets
stored (auth patterns, verified workflows, crawl maps, drift fingerprints, id
maps) see **[docs/h8-web-memory.md](h8-web-memory.md)**.

The implementation lives in `hydra_aci/heads/head8_archive.py`
(`KnowledgeArchive`) and `hydra_aci/memory/freshness.py`
(`FreshnessChecker`).

## The problem: a stored fingerprint is not evidence the source agrees

`KnowledgeArchive.get_cached_tools()` / `check_drift()` answer "is the cache
usable?" purely from *stored* columns — a fingerprint hash written at the
last successful crawl. Nothing about that column re-asks the live source at
read time. A warm mount could otherwise silently serve a tool list or action
sequence against a page whose shape, auth flow, or API contract has since
changed. `hydra_aci/memory/freshness.py` exists to close exactly this gap
(module docstring, `freshness.py:3-32`).

## Read-time freshness: TTL as a pre-filter, never as proof

`FreshnessChecker.check_liveness(url, cached_validators, policy=...)`
(`freshness.py:270-433`) is a **read-time gate**, not a write-time
bookkeeping update. Its hard invariant, stated in the module docstring and
enforced by every branch of the implementation:

> `check_liveness` must NEVER return `fresh=True` solely because the cached
> generation's own stored fingerprint/hash matches what is passed in.

Concretely, the method takes one of four paths:

1. **`revalidate=False`** (an explicit, documented opt-out) — freshness is
   reported from age alone, but honestly labeled `reason="revalidate_disabled"`
   or `reason="ttl_expired_no_revalidate"` — never `"live_match"`, a name
   reserved for an actual confirmed probe.
2. **TTL not yet expired** — a probe is skipped as a cost optimization, but
   the verdict is `reason="ttl_not_expired_no_probe_needed"`, making the skip
   transparent rather than implying a live check happened.
3. **TTL expired, no probe transport configured** — fails closed:
   `fresh=False, reason="no_probe_configured"`. Unknown liveness is treated
   as not fresh, never as fresh-by-default.
4. **TTL expired, probe available** — issues a conditional `HEAD` via
   `HttpxConditionalProbe` (in `memory/freshness.py`, through `EgressPolicy`) with `If-None-Match` /
   `If-Modified-Since`. A `304` is `fresh=True, reason="not_modified_304"`; a
   `200` with a changed `ETag`/`Last-Modified` is `fresh=False`; a transport
   exception is caught and reported as `fresh=False, reason="probe_failed"`
   — fail-closed, never fail-open (`freshness.py:369-379`).

### Per-source-type TTL

`SourceType` (`freshness.py:46-59`) and `DEFAULT_SOURCE_TTL_SECONDS`
(`freshness.py:68-74`) give each artifact class a different default window
before revalidation is even attempted: versioned contracts (`openapi`,
`graphql`) get a generous 24-hour window; inferred/structural shapes
(`observed_xhr`: 15 minutes, `dom`/`screenshot`: 5 minutes) get short ones,
because they can change on every deploy. `FreshnessPolicy.resolved_max_age_seconds()`
picks an explicit override when given, else the source-type default.

## Tenant isolation

Every H8 record table carries a leading `tenant TEXT NOT NULL DEFAULT
'default'` column as part of its primary key (e.g.
`PRIMARY KEY(tenant, domain, capability_id)` for `h8_drift_fingerprints`,
`head8_archive.py:209-221`). Every read/write method on `KnowledgeArchive` —
`get_profile`, `save_auth_pattern`, `get_verified_workflows`,
`save_crawl_map`, `save_drift_fingerprint`, `map_capability_id`,
`export_memory`, `import_memory`, `forget_domain`, `memory_stats`,
`search_tools`, `log_execution` — takes a `tenant: str = "default"` keyword
and scopes its `WHERE`/`INSERT` clause on it (`head8_archive.py:811-1690`).
Callers that never pass `tenant=` are pinned to the `'default'` tenant and see
no behavior change — tenancy is additive, not a breaking migration for
existing single-tenant use.

`forget_domain` (`head8_archive.py:1433-1461`) deletes only the given
tenant's rows across every tenant-scoped table — other tenants' rows for the
same domain are left untouched. `VectorStore`'s `tool_embeddings` table is
deliberately excluded from the tenant filter: `VectorStore` itself is not
tenant-aware and only ever writes under the `'default'` tenant, so it is
treated as shared, never wiped by a non-default tenant's `forget_domain`
call.

## Schema migrations

`KnowledgeArchive._migrate(conn)` (`head8_archive.py:667-706`) runs pending
schema migrations keyed by `PRAGMA user_version`, applying each registered
version-transition step in order. The shipped v0 -> v1 migration
(`head8_archive.py:24-276`) is the tenant-column rebuild: for every
domain-keyed table whose primary key needs a leading `tenant` column, SQLite
can't `ALTER TABLE` a primary key in place, so
`_rebuild_table_with_leading_tenant` (`head8_archive.py:66-93`) creates the
new `tenant`-keyed schema under a temporary name, copies every existing row
across (backfilling `tenant='default'`), then drops the renamed original.
The rebuild is idempotent — it is a no-op when the table already has a
`tenant` column — so it is safe to run on every startup, on a database
mid-migration (e.g. the process was killed between steps), and on a
brand-new database whose tables were already created with the column by
`_init_db`.

## Public management surface

SDK:

```python
sdk.memory.stats(domain=None)
sdk.memory.export(domain)
sdk.memory.import_(bundle)
sdk.memory.forget(domain)
```

MCP: `hydra_memory` supports `stats`, `export`, and `forget`. Import is
intentionally SDK-only so MCP payload bounds can be designed deliberately
before remote clients send large memory bundles.

## Redaction

`KnowledgeArchive` rejects web-memory payloads containing redaction
sentinels, canary secret markers, bearer tokens, API-key-looking values, or
scalar values under secret-looking keys (`password_value`, `authorization`,
`api_key`, `secret`, `token`) — see `_memory_payload_has_secret`
(`head8_archive.py:985-1049`). Descriptor fields such as
`field_type="password"` or `cookie_names=["sessionid"]` are allowed because
they describe *shape*, never a secret *value*.

## Honest current-state and limitations

- `FreshnessChecker` is wired against a live `httpx`-based conditional-GET
  transport (`HttpxConditionalProbe`), but it is a cheap `HEAD`/conditional
  check, not a full content-diff — a source that changes shape without
  changing its `ETag`/`Last-Modified` will not be caught by this check alone.
- Tenant isolation covers every H8-owned table; it does not (and is not
  intended to) provide OS-level or process-level multi-tenant sandboxing —
  it is a data-scoping contract inside one `KnowledgeArchive` instance.
- The migration registry currently declares one step (v0 -> v1, the tenant
  column). It is a real, tested runner (not a stub), but only as many steps
  exist as have actually shipped.
