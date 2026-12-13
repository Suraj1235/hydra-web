# HYDRA v2 - Integration Plan

## 1. Module Boundaries

### Tier 0 (API Replay)
- Interacts purely with MongoDB (for retrieved endpoint schemas) and `curl_cffi` for direct TLS-impersonated calls.
- Boundary: Returns `FetchResult` directly to `ExtractionEngine(Mode 0: Direct JSON)` bypassing HTML parsing entirely.

### Tier 1 (curl_cffi) vs Tier 3 (Camoufox)
- Tier 1: Fast, static/SSR fetch. Handles Cloudflare TLS checking natively. Does *not* execute JS.
- Tier 3: Slow, SPA render. Uses `camoufox.AsyncCamoufox` and `browserforge` to bypass advanced bot detection (DataDome).
- Boundary Constraint: Escalation happens via `FetchEngine.fetch()`. If Tier 1 hits a challenge page or `< 1000 chars` of HTML, auto-escalate to Tier 3.

### Cache Engine (Redis)
- Intercepts calls *before* the Fetch Engine.
- If Hot/Warm cache hit, return immediately.
- If Warm cache hit, return immediately AND dispatch `asyncio.create_task()` to the Fetch Engine for background refresh.

## 2. DB Migration Strategy (MongoDB)
- Schema for `APIEndpoint` and `ProxyReputation` is append-only.
- All documents require an `updated_at` and `created_at` timestamp.
- No dropping fields. Deprecate by appending a `_legacy` suffix if necessary.

## 3. External Dependency Wiring
- **MongoDB**: Used for long-term API discovery patterns and Proxy reputation tracking.
- **Redis**: Used for high-throughput, low-latency session persistence, caching (Hot/Warm/Stale), and rate limiting.
- **CapSolver API**: Last resort (Tier 4) fallback when all other stealth measures fail.
- **Gemini (LLM)**: Used for Mode 3 extraction ONLY on first pass of an unknown structure to generate a reusable CSS schema.

## 4. Deployment Constraints
- **Docker**: Must run on an image capable of headless Chromium/Firefox (via Playwright/Camoufox dependencies). Requires `libnss3`, `libgbm1`, etc.
- **Network**: The Docker container needs outbound internet access over port 443 with SNI passthrough uninhibited by corporate MITM proxies (or `curl_cffi` will fail).
