# HYDRA ACI: Detailed Implementation Plan
**Focus:** "Internet for Agents" (DOM/API-centric, High-Stealth, CPU-Efficient)

## 1. Core Architecture & Philosophy
HYDRA ACI is not a visual desktop automation tool. It is the "sensory and motor system" for AI agents to interact with the internet efficiently. It operates on a **6-Tier Access Strategy**, starting from cost-free API calls and only escalating to heavy browser emulation when absolutely necessary. 

**Key Directives:**
*   **Avoidance Over Solving:** Defeat CAPTCHAs through mathematically perfect browser/network spoofing (Camoufox, BrowserForge, TLS/JA3 spoofing) rather than heavy ML solvers.
*   **P4 Learning (Learn Once, Free Forever):** Use LLMs (Crawl4AI/Stagehand) *once* per site to learn schemas or actions, then generate deterministic CSS/XPath or cached API calls for all future interactions.
*   **Headless VM Optimized:** No reliance on GPUs or heavy Vision-Language Models (VLMs) for core operations.

---

## 2. Component Implementation Breakdown

### Phase 1: The Foundation (Orchestration & State)
**Objective:** Build the Universal Search and Access Layer (USAL), the Source Registry, and the persistent state management.

1.  **Source Registry (`hydra/core/registry.py`)**
    *   **Backend:** SQLite (local dev) or PostgreSQL/Redis (production).
    *   **Purpose:** Stores all learned knowledge per domain.
    *   **Data Models:**
        *   `DomainConfig`: Minimum viable access tier (Tier 0-3), CAPTCHA encounter rate, stealth requirements (e.g., `requires_residential_proxy: true`).
        *   `DiscoveredAPI`: Endpoints, required headers, and token TTLs discovered via network interception.
        *   `LearnedSchema`: The deterministic CSS/XPath extraction rules generated after an LLM extraction pass.
        *   `ActionCache`: Stagehand DOM-element mappings for multi-step workflows.

2.  **Discovery Engine (`hydra/discovery/`)**
    *   **Meta-Search (`searxng.py`):** Integration with a self-hosted SearXNG instance.
        *   *Logic:* If USAL receives an unknown query (e.g., "buy refurbished IBM Model M"), it queries SearXNG across 70+ engines, extracts the top 5 URLs, and feeds them to the Extraction Engine.
    *   **Passive Discovery (`passive.py`):** Inspired by Katana. Uses `curl_cffi` to rapidly probe `robots.txt`, `sitemap.xml`, and common API paths (`/api/v1/`, `/graphql`).

3.  **USAL Query Router (`hydra/usal/router.py`)**
    *   **Purpose:** The entry point for agents (Claude Code, LangChain).
    *   **Logic:** Receives an intent -> checks Registry -> fans out concurrent requests to known sources using the lowest possible Access Tier -> merges, deduplicates, and ranks the JSON results.

### Phase 2: The 6-Tier Access Escalation Chain
**Objective:** The engine that bypasses anti-bot protections, starting cheap and escalating automatically.

1.  **Tier 0 (API Replay) & Tier 1 (Fast HTTP)**
    *   **Tool:** `curl_cffi` (MIT).
    *   **Implementation:** `hydra/access/tier_http.py`
    *   **Capabilities:** Perfectly spoofs Chrome/Safari TLS (JA3/JA4) and HTTP/2/3 fingerprints. 
    *   **Logic:** If the Registry has a known API (Tier 0), call it directly. If not, attempt to fetch the raw HTML (Tier 1). If the response is an empty SPA shell (`<div id="root"></div>`) or a Cloudflare block, escalate.

2.  **Tier 1.5 (Fast JS Execution)**
    *   **Tool:** Light Panda (AGPL-3.0).
    *   **Implementation:** `hydra/access/tier_fastjs.py`
    *   **Capabilities:** Zig-based headless browser. 11x faster than Chrome, 9x less RAM.
    *   **Logic:** Use for JavaScript-rendered sites (React/Vue) that do *not* have aggressive bot protection. If Light Panda is blocked (e.g., by DataDome), flag the domain in the Registry (`needs_stealth=True`) and escalate to Tier 2/3 permanently.

3.  **Tier 2 & Tier 3 (Maximum Stealth & Camouflage)**
    *   **Tools:** Scrapling's StealthyFetcher and Camoufox (MPL 2.0).
    *   **Implementation:** `hydra/access/tier_stealth.py`
    *   **Capabilities:** 
        *   **Camoufox:** A patched Firefox distribution with C++ level fingerprint injection (spoofs WebGL, Canvas, AudioContext without detectable JS overrides).
        *   **BrowserForge:** Injects mathematically correlated, real-world fingerprints (e.g., ensuring a spoofed Mac User-Agent matches Mac fonts and GPU).
    *   **Network Interception:** Crucially, every time Tier 3 is used, it passively records all XHR/Fetch/WebSocket traffic. If it identifies a clean JSON API, it saves it to the Registry. *A Tier 3 visit today unlocks a Tier 0 visit tomorrow.*

### Phase 3: Advanced Telemetry Defeat (Avoidance > Solving)
**Objective:** Prevent visual CAPTCHAs from ever triggering by simulating human behavior perfectly.

1.  **Behavioral Simulation (`hydra/stealth/behavior.py`)**
    *   **Mouse Movements:** Implement Bezier curve trajectory math (inspired by `Ghost-Cursor`). Playwright's default `page.click()` teleports the mouse, which Turnstile instantly flags. We must simulate acceleration, deceleration, and micro-jitters.
    *   **Keystroke Dynamics:** Add Gaussian-distributed delays between keystrokes (e.g., bursts for common words, longer pauses for special characters).
    *   **The "Trust Warmup":** Before interacting with a Turnstile iframe, the agent must randomly move the mouse, scroll, and pause for 2-5 seconds, proving "human presence" to the background telemetry scripts.

2.  **Network-Level OS Normalization (`hydra/stealth/network.py`)**
    *   **TCP Obfuscation:** If HYDRA runs on a Linux Docker container but BrowserForge spoofs a Windows profile, DataDome checks the TCP Time-To-Live (TTL). Linux TTL is 64; Windows is 128. HYDRA must route through a proxy or use `iptables` rules to rewrite the TTL to match the spoofed OS fingerprint perfectly.

### Phase 4: Extraction & Understanding
**Objective:** Convert raw HTML/DOM into structured, schema-validated JSON.

1.  **Fast Parsing (Mode 1 & Mode 2)**
    *   **Tool:** Scrapling.
    *   **Implementation:** `hydra/extract/fast_parser.py`
    *   **Mode 1 (Deterministic CSS):** If the Registry has learned CSS/XPath selectors for this domain + schema, apply them instantly.
    *   **Mode 2 (Adaptive):** If CSS fails (site redesigned), use Scrapling's element fingerprinting (DOM depth, sibling position) to auto-relocate the elements and self-heal the selectors.

2.  **LLM Extraction & Schema Learning (Mode 3 & Mode 4)**
    *   **Tool:** Crawl4AI (for HTML -> clean Markdown) + LiteLLM (for multi-provider LLM support).
    *   **Implementation:** `hydra/extract/llm_learner.py`
    *   **Logic:** If it's a new site (no learned CSS), pass the cleaned Markdown to an LLM (e.g., Claude 3.5 Haiku) to extract the JSON schema.
    *   **The P4 Loop:** Once the LLM returns the JSON, immediately fire a secondary background task: *"Given this HTML and this extracted JSON, generate the CSS selectors that produce this output."* Validate the generated CSS. If successful, save it to the Registry. Future extractions are now free.

### Phase 5: Interaction & Dynamic MCP Generation
**Objective:** Allow agents to act on pages (click, fill forms) and automatically expose those capabilities as MCP tools.

1.  **Interaction Engine (`hydra/interact/stagehand_wrapper.py`)**
    *   **Tool:** Stagehand v3.
    *   **Logic:** Wraps `stagehand.act()`. When an agent says "Click Add to Cart", Stagehand reads the accessibility tree, uses a cheap text LLM to find the element, and executes the click.
    *   **Action Caching:** HYDRA intercepts the LLM's element mapping and caches it in the Registry. If the same action is requested on the same page layout, it replays the click without hitting the LLM.

2.  **Dynamic MCP Generator (`hydra/mcp/generator.py`)**
    *   **Logic:** Uses Stagehand's `observe()` API to scan a new page. `observe()` returns a list of actionable capabilities (e.g., "Search Bar", "Filter Dropdown").
    *   HYDRA translates these capabilities into standard JSON Schema definitions and registers them as dynamic MCP tools (e.g., `zomato_search`, `zomato_add_to_cart`). The agent (Claude Code) immediately gains these new tools.

### Phase 6: Authentication & State Management
**Objective:** Manage credentials, OAuth, and interactive OTP logins securely.

1.  **Credential Vault (`hydra/auth/vault.py`)**
    *   **Tool:** OneCLI.
    *   **Logic:** HYDRA never holds raw API keys in memory. It uses OneCLI's local Rust proxy to inject credentials into HTTP requests transparently.

2.  **OAuth Management (`hydra/auth/oauth.py`)**
    *   **Tool:** Nango (Self-hosted via Docker).
    *   **Logic:** Manages the lifecycle and automatic refresh of OAuth tokens for the 700+ supported APIs.

3.  **Interactive Login Flow (`hydra/auth/interactive.py`)**
    *   **Logic:** For sites without OAuth (e.g., requiring SMS OTP). HYDRA uses Camoufox to navigate to the login page -> Stagehand enters the phone number -> HYDRA suspends and prompts the user (via CLI/webhook) for the OTP -> Stagehand enters the OTP -> Camoufox captures the resulting session cookies and stores them in the Registry for future Tier 1/Tier 3 requests.

---

## 3. Deployment & Integration

1.  **Standalone CLI / Server (`hydra serve`)**
    *   Exposes the framework via REST API or as an MCP Server (`hydra serve --mcp`).
    *   Agents like Claude Code connect via `claude mcp add hydra -- hydra serve --mcp`.
2.  **Dockerization**
    *   Provides a container pre-loaded with the patched Camoufox binaries, Light Panda, and Python 3.10+ dependencies.
3.  **Agent Integrations**
    *   Provide standard adapters for LangChain, CrewAI, and OpenClaw.

## 4. Immediate Next Steps (Bootstrapping)
1.  **Initialize Project Structure:** Create the Python package layout (`hydra/core`, `hydra/access`, `hydra/extract`).
2.  **Setup the Registry:** Implement the SQLite-backed `SourceRegistry` to hold domain configurations.
3.  **Build Tier 1 (HTTP):** Implement the `curl_cffi` fetcher for fast API/HTML retrieval.
4.  **Build Mode 1 & 2 (Fast Extraction):** Integrate Scrapling to parse HTML using CSS/XPath.
5.  **Build Mode 3 (LLM Fallback):** Integrate Crawl4AI markdown generation and a LiteLLM extraction call.