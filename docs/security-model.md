# Security Model

Hydra's security architecture is a set of independent, composable
choke-points rather than one monolithic "safety layer": secrets never leave
Head 6 as plaintext, DOM injection has exactly one owner, network egress is
policy-evaluated before every request (with DNS pinning), and mutating
actions require an explicit, exact-call approval. Each is described below
with its file:line home and its honest limitations.

## H6 opaque secret handles — never inlined

`hydra_aci/heads/head6_vault.py` defines `SecretHandle`
(`head6_vault.py:114-140`), a frozen dataclass carrying only an opaque
`handle_id` plus non-secret scope hints (`domain`, `field_role`). It is
"the only thing Head 6 hands to other heads (or to descriptors, logs, or
traces) when a secret needs to be *referenced* without being *read*"
(docstring, `head6_vault.py:118-120`). The plaintext value is never a field
on the dataclass.

`SecurityVault.secret_handle(...)` (`head6_vault.py:1236-1276`) mints a
handle; `SecurityVault.resolve_handle(handle)` (`head6_vault.py:1278-...`)
is the *only* way to turn a handle back into plaintext, and it type-checks
its argument (`isinstance(handle, SecretHandle)`) so a hand-constructed
duck-typed object cannot forge a resolution.

For DOM injection, `InjectionDescriptor` (`head6_vault.py:142-159`) carries
`(selector_hint, handle_id, field_role)` across the Head 6 -> Head 5
boundary — never `(selector, plaintext_value)`. `RequestSigner`
(`head6_vault.py:161-...`), used for authenticated structured requests,
keeps plaintext values inside Head 6 as well: callers ask it to attach
headers or redact a payload, never to hand back raw secret values as a
standalone return.

## H5-only DOM secret injection

`BiometricCamouflage.execute_injection(page, descriptor, vault)`
(`heads/head5_camouflage.py:107-170`) is "the Head-5-owned replacement for
the optional-`camouflage` DOM-write path inside `SecurityVault.inject_secret`"
(docstring, `head5_camouflage.py:115-129`) — it collapses a real prior boundary
violation, where a missing `camouflage` argument fell back to a raw
`element.evaluate` DOM write of the plaintext secret. Its contract:

1. The element is located **before** anything is resolved — if the selector
   can't be found, nothing was ever decrypted (`head5_camouflage.py:154-158`).
2. The plaintext is resolved from the vault **inside** this call via
   `SecurityVault.resolve_handle`, using a locally-reconstructed
   `SecretHandle(handle_id=descriptor.handle_id)` — any domain/field_role
   asserted elsewhere is informational only; `resolve_handle` enforces scope
   from the vault's own record captured at mint time, so nothing here can
   widen scope (`head5_camouflage.py:160-165`).
3. The value lives only as long as it takes to type it with
   `human_type(..., is_secret=True)`, and is explicitly `del`eted in a
   `finally` block so it never outlives the call frame
   (`head5_camouflage.py:166-170`).

`SecretInjectionUnavailableError` (`head6_vault.py:102-111`) is raised when
no Head-5 `execute_injection`-capable camouflage is available — `inject_secret`
fails **closed** in that case; it never falls back to a raw DOM write.

## Egress policy: SSRF protection with DNS pinning

`hydra_aci/egress.py`'s `EgressPolicy.evaluate(url)`
(`egress.py:205-292`) is the single gate every outbound HTTP request should
pass through. It:

- Rejects cloud metadata hosts outright (`metadata.google.internal`,
  `metadata.azure.internal`, `instance-data`, and the
  `*.metadata.google.internal` suffix) — `EgressReason.BLOCKED_METADATA`
  (`egress.py:215-222`).
- Resolves the host (or accepts a literal IP) and rejects any resolved
  address that is not public (`_is_public_address` excludes loopback,
  link-local, private, multicast, unspecified, and reserved ranges,
  `egress.py:117-128`) unless it was explicitly granted via `EgressGrant`
  (`egress.py:264-279`) — closing the classic DNS-rebinding SSRF hole where a
  hostname resolves to a private address only at request time.
- `EgressPolicy.request(...)` (`egress.py:300-...`) then re-validates and
  **pins** the connection to the address that was actually checked
  (`_pinned_url`, `egress.py:179-190`), setting the logical `Host` header
  separately — so a second DNS lookup performed by the underlying HTTP
  client cannot silently connect somewhere the policy never evaluated.
- Every redirect hop is re-evaluated through the same `require()` call
  before it is followed (`egress.py:317-330`), an HTTPS -> HTTP downgrade on
  redirect is refused (`EgressReason.TLS_DOWNGRADE`, `egress.py:368-376`),
  and a redirect limit (`max_redirects`, default `DEFAULT_MAX_REDIRECTS` =
  `20`, matching browsers and httpx) is enforced
  (`EgressReason.TOO_MANY_REDIRECTS`, `egress.py:355-363`). The limit
  guarantees termination only — safety comes from the per-hop `require()`
  above, which every hop runs regardless of the limit.
- When the pinned address refuses the **connection**, the request fails over
  to the next address in the same validated set (`_send_first_reachable`),
  bounded by `_MAX_ADDRESS_ATTEMPTS` and interleaved by address family
  (RFC 8305 §4). This does not widen the boundary: `evaluate` refuses the
  whole decision if *any* member of `resolved_addresses` is non-public, so
  every candidate has passed the identical check, every attempt is pinned,
  and there is no fallback to the unpinned hostname. Only connect-phase
  failures fail over — a request that was delivered may have landed.

## Mutation approval: exact-call, short-lived, non-reusable

`hydra_aci/side_effects.py` classifies every action into a `SideEffect`
(`READ_ONLY`, `IDEMPOTENT_WRITE`, `MUTATING`, `DESTRUCTIVE`, `FINANCIAL`,
`AUTHENTICATION`, `UNKNOWN` — `side_effects.py:13-20`) via
`classify_http_operation` / `classify_tool_operation`, and
`MutationPolicy.evaluate(side_effect, approved=...)`
(`side_effects.py:239`) turns that classification plus an approval flag into
a `MutationDecision` (`allowed`, `reason`, `requires_approval`).

Approvals themselves are scoped by `MutationAuthorizationStore`
(`side_effects.py:77-...`) to an exact `(session_id, capability_id,
argument_fingerprint)` tuple with a short TTL (`grant(..., ttl_seconds=60.0)`,
`side_effects.py:88-99`) — `argument_fingerprint` is a SHA-256 of the
canonicalized arguments (`side_effects.py:50-52`), so an approval for one
call's exact arguments does not cover a different call to the same
capability, and expires on its own rather than persisting indefinitely.

## Secret-canary audit

`hydra_aci/audit/redaction.py` provides a standalone scanner:
`python -m hydra_aci.audit.redaction --canary VALUE --json PATH ...` scans
Hydra artifacts (text files and the H8 archive SQLite databases) for a known
canary secret value the operator supplies, so a real integration/E2E run can
prove a specific secret never leaked into logs, traces, or the archive. The
report includes only a SHA-256 hash of the canary and match locations — the
module docstring is explicit that "the raw canary is never echoed by this
module" (`audit/redaction.py:3-6`), and `_scan_sqlite_db` /
`_scan_text_file` (`audit/redaction.py:212-253`) only ever compare against
and report locations for the supplied canary, never dump surrounding secret
context.

Separately, `capabilities.py`, `runtime/bindings.py`, and
`heads/head8_archive.py` each reject a hard-coded `hydra_canary_secret`
sentinel value wherever untrusted payload content is validated
(`capabilities.py:315,329`; `runtime/bindings.py:114`;
`head8_archive.py:1012`) — a defense-in-depth check that a redaction
sentinel never round-trips back out through a stored/compiled artifact.

## Honest current-state and limitations

- These are independent mechanisms, not one certified "security product":
  `SecretHandle`/`execute_injection` protect DOM-write paths; `EgressPolicy`
  protects outbound HTTP; `MutationAuthorizationStore` protects side-effecting
  tool calls. A caller that bypasses these seams entirely (e.g. constructs
  raw HTTP requests outside `EgressPolicy`) is not covered by them.
- `EgressPolicy`'s public-address check is IP-range-based
  (`ipaddress.is_global`/`is_private`/etc.); it does not maintain a curated
  deny-list beyond the metadata hosts and whatever ranges Python's
  `ipaddress` module classifies as non-public.
- The canary audit (`audit/redaction.py`) is an operator-invoked scan against
  a supplied canary value, not a continuously-running leak-detection
  service; it proves the *absence* of one known value in the artifacts it is
  pointed at, not the absence of all possible secret material in every
  artifact Hydra ever produces.
- Any headline claim about "secrets never leaked into agent context" is
  tracked as a gated benchmark claim (`benchmarks/claims.json`'s
  `secrets_never_in_context` id) rendered only through
  `scripts/render_claims.py` — it is not asserted as a measured statistic in
  this document.
