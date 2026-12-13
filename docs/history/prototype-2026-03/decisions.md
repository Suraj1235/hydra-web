# Architectural Decisions

## System Classification
**ENTERPRISE**
- **Rationale**: Multi-layer, highly complex web scraping infrastructure with adversarial evasion, persistent state management (Redis), and background asynchronous orchestration. Contains critical data flows for a commerce engine (TOBE).

## Key Tensions & Resolutions

### Tension 1: Performance (4-second SLA) vs. Stealth (Realistic browsing)
- **Problem**: Serving a cart in 4 seconds is impossible if a request encounters Cloudflare Turnstile or DataDome (Tier 3/4 takes 3-15 seconds).
- **Resolution**: Aggressive 3-tier caching with background refresh. First-time fetch may be slow, but subsequent requests hit the Hot (<10ms) or Warm cache.

### Tension 2: Cost vs. Scale
- **Problem**: LLM extraction (Gemini Flash) and Residential Proxies are expensive if used on every request.
- **Resolution**: LLM is used *only* as a fallback (Mode 3) and generates a CSS schema for future use. Proxies are used selectively based on domain requirements (e.g., datacenter IPs for APIs if they aren't blocked, residential for Cloudflare-protected HTML pages).

## Domain Handlers Activated
- **Stealth Web Crawler**: Browser fingerprint randomization, residential proxies, CAPTCHA bypass, behavioral simulation.
- **API Security (Reverse)**: Reversing APIs via network interception and API discovery engine.
- **Multi-Tenant SaaS / Commerce Engine**: Integration with TOBE's platform structure.

## Core Technologies
- Python 3.11+
- curl_cffi (Tier 1 fetching)
- Camoufox (Tier 3/4 fetching)
- BrowserForge (Fingerprinting)
- Redis (Async connection pooling for cache/sessions)
- litellm (LLM routing)
- mcp (Claude Code interface)
- scrapling, crawl4ai (Extraction)