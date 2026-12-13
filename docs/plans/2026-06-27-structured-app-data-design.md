# Structured App Data Design

## Goal

Hydra should discover machine-readable data embedded in modern web apps before it falls back to human-facing UI control. This closes part of the gap between API-first discovery and DOM interaction for sites that do not publish OpenAPI, GraphQL, or MCP, but do ship hydration payloads such as Next.js `__NEXT_DATA__`, Nuxt state, or JSON-LD.

## Recommended Approach

Add a Head 1 root-page scan for bounded embedded app data and expose each discovered source as a small no-browser tool. The tool action is `static_data_query`, handled by `ActionExecutor`, so the SDK API-first path can satisfy read/extract goals without launching a browser. The tool schema stays tiny (`path` and `query` are optional); the structured payload lives in tool metadata after depth/size bounding and secret-key redaction.

## Alternatives Considered

1. **Expose raw hydration JSON directly in `api_results`.** Simple, but not callable by harnesses and easy for agents to ignore.
2. **Infer private API endpoints from framework payloads.** Potentially powerful, but brittle and larger than this slice. It should come after Hydra can reliably capture and query the payloads.
3. **Wait for browser DOM compilation and use `evaluate_js`.** Works only after browser launch and keeps Hydra dependent on a page runtime built for humans.

## Data Flow

1. `ProtocolScout._discover_from_root()` fetches `/` as today.
2. `_extract_app_data_sources(html, base_url)` parses known embedded-data scripts.
3. `_build_app_data_tools(sources)` creates `static_data_query` tools with compact descriptions and bounded redacted payloads in `meta.app_data`.
4. Head 4 merges those tools with other Head 1 fallback tools.
5. SDK API-first considers `static_data_query` a no-browser structured action.
6. `ActionExecutor._static_data_query()` returns either the full bounded payload, a dotted `path`, or shallow matches for a `query`.

## Safety and Bounds

Payloads are redacted with the same key-based secret redactor used for logs and trace archives. Each source is depth-limited, key-limited, list-limited, and string-limited before it is attached to tool metadata, keeping tool budgets predictable. If parsing fails, Head 1 silently skips that source.

## Tests

- Unit-test extraction of Next.js, Nuxt, and JSON-LD payloads.
- Unit-test tool generation and metadata redaction/bounding.
- Unit-test `static_data_query` path/query behavior.
- Integration-test root discovery populating `app_data_sources` and fallback tools.
- API-first test proves a matching app-data tool can satisfy a read goal without browser launch.
