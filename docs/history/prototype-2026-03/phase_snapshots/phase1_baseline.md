# Phase 1: Baseline

## Classification
ENTERPRISE (Multi-layer evasion, persistent Redis state, high-performance caching for 4s SLA).

## Active Domain Handlers
- Stealth Web Crawler (BrowserForge + Camoufox + Residential Proxies)
- API Security Reverse Engineering (Discovering APIs via Network Interception)

## Selected Stack
- **Layer 0 (Stealth)**: BrowserForge, Camoufox, Residential Proxies, CapSolver
- **Layer 3 (Fetch)**: curl_cffi (Tier 1), Camoufox (Tier 3/4)
- **Layer 5 (Extract)**: Scrapling, Crawl4AI
- **State**: Redis (Async)

## Research Checkpoint Summary
- `browserforge` generates JA3-compatible fingerprint headers, but TLS is handled by `curl_cffi` or `camoufox`
- `camoufox` uses `browserforge.injectors.playwright` to override the navigator fingerprint.
- `curl_cffi` requires `AsyncSession` to avoid connection overhead/memory leaks (module-level `.get()` is deprecated for our use case).

## Unresolved Risks
- Redis connection pooling overhead under extreme load.
- Turnstile/DataDome updating their JS challenges faster than Camoufox C++ patches can adapt.

## Credential Status
- Redis: Provided (local default)
- Proxy: Provided
- CAPTCHA: Provided
- LLM: Provided (Gemini)

## Next Phase Plan (Phase 2: Link)
1. Define module boundaries for the 5-tier fetch engine.
2. Finalize Redis schema for session management, API discovery, and caching.
3. Lock deployment target constraints (Docker).
