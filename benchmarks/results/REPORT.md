# Hydra Benchmark Report

Generated: 2026-08-15T19:29:14.945558Z
Requested suite: `local-13`
Effective suite: `local-13`
Competitive evidence: Yes
Ready for category-leader live tests: Yes

## Usability Coverage

Candidate: `hydra`; baseline: `browser_use`
AI-usable lift: 28.6 percentage points (relative lift: 1.4)
Competitive evidence: Yes

## Category-Leader Gate Report

Category gates passed: No
- `task_pass_rate`: hydra=1.0 baseline=1.0 delta=0.000 ci=[0.000, 0.000] n=12 passed=False
- `task_pass_rate`: hydra=1.0 baseline=0.667 delta=0.333 ci=[0.111, 0.667] n=9 passed=True

## Fairness Audit

Fair-contract (identical prompt bytes per task): Pass
Model pin (BENCH_LLM_MODEL enforced): Pass
Convenient-n_a warning: browser_use/T10, crawl4ai/T10, crawl4ai/T4, browser_use/T5, crawl4ai/T5, browser_use/T6, crawl4ai/T6, browser_use/T7, crawl4ai/T7, browser_use/T8, browser_use/T9

# Hydra Benchmark Results

**Run ID:** `bec253ff-e436-463c-a11f-8a0e80c1ccd7`
**Timestamp:** 2026-08-15T19:10:28.549663Z
**Adapter:** hydra
**Mode:** live
**Competitive evidence:** Yes

**Summary:** 13 passed, 0 skipped, 0 failed out of 13 tasks
**Total wall-clock:** 115.57s
**Est. tokens:** 0
**AI-usable coverage:** 13/13 (100.0%)
**No-browser usable coverage:** 8/13 (61.5%)
**Verifier coverage:** 91.7% (target 90.0%, uncovered: browser_action.unannotated)

| Task | Title | Success | Steps | Browser | Wall (s) | Est. Tokens | Notes |
| ---- | ----- | ------- | ----- | ------- | -------- | ----------- | ----- |
| T1 | list_products | True | 1 | No | 10.201 | 0 | completed \| two-part success: scorer=True verifier[RequestLogVerifier]=True (re |
| T2 | extract_price | True | 1 | Yes | 2.925 | 0 | 3/3 runs passed (pass@1=1, pass@3=1) |
| T3 | crawl_site | True | 3 | No | 15.543 | 0 | crawled 3 pages \| 3/3 runs passed (pass@1=1, pass@3=1) |
| T4 | fill_contact | True | 5 | Yes | 58.377 | 0 | autonomous run(): 3 fields typed, submit=yes, submission_marker=yes, status=comp |
| T5 | replay_repeat | True | 2 | Yes | 1.766 | 0 | run1 status=replayed, run2 status=replayed, cache_hit=True \| 3/3 runs passed (p |
| T6 | trace_replay | True | 2 | Yes | 1.837 | 0 | run1 status=replayed, run2 status=replayed, cache_hit=True \| 3/3 runs passed (p |
| T7 | cache_warmup | True | 2 | Yes | 1.869 | 0 | run1 status=replayed, run2 status=replayed, cache_hit=True \| 3/3 runs passed (p |
| T8 | layout_drift | True | 1 | No | 0.792 | 0 | HydraSDK scrape: layout drift scrape \| 3/3 runs passed (pass@1=1, pass@3=1) |
| T9 | docs_extraction | True | 1 | No | 0.993 | 0 | HydraSDK scrape: docs extraction scrape \| 3/3 runs passed (pass@1=1, pass@3=1) |
| T10 | adapter_parity | True | 2 | No | 4.849 | 0 | Hydra adapter parity: execute plus scrape product payloads (no compiled capabili |
| T11 | scrape_markdown | True | 1 | No | 0.783 | 0 | HydraSDK scrape: markdown/links/metadata scrape \| two-part success: scorer=True |
| T12 | structured_extract | True | 1 | No | 3.893 | 0 | HydraSDK structured extract \| two-part success: scorer=True verifier[RequestLog |
| T13 | crawl_pages | True | 3 | No | 11.741 | 0 | crawled 3 pages \| two-part success: scorer=True verifier[RequestLogVerifier]=Tr |


# Hydra Benchmark Results

**Run ID:** `82a3f7b9-8ce2-4823-b754-10cdc5125fff`
**Timestamp:** 2026-08-15T19:16:15.452975Z
**Adapter:** browser_use
**Mode:** live
**Competitive evidence:** Yes

**Summary:** 5 passed, 0 skipped, 2 failed out of 13 tasks
**Total wall-clock:** 242.13s
**Est. tokens:** 0
**AI-usable coverage:** 5/7 (71.4%)
**No-browser usable coverage:** 0/7 (0.0%)

| Task | Title | Success | Steps | Browser | Wall (s) | Est. Tokens | Notes |
| ---- | ----- | ------- | ----- | ------- | -------- | ----------- | ----- |
| T1 | list_products | True | 4 | Yes | 26.391 | 0 | browser_use via browser_use.ChatGoogle(pinned:gemini-2.5-flash); browser_use.Age |
| T2 | extract_price | True | 2 | Yes | 12.700 | 0 | browser_use via browser_use.ChatGoogle(pinned:gemini-2.5-flash); browser_use.Age |
| T3 | crawl_site | True | 7 | Yes | 39.987 | 0 | browser_use via browser_use.ChatGoogle(pinned:gemini-2.5-flash); browser_use.Age |
| T4 | fill_contact | True | 3 | Yes | 20.053 | 0 | browser_use via browser_use.ChatGoogle(pinned:gemini-2.5-flash); browser_use.Age |
| T5 | replay_repeat | n_a | 0 | Yes | 0.000 | 0 | replay/cache/parity has no browser-use analogue |
| T6 | trace_replay | n_a | 0 | Yes | 0.000 | 0 | replay/cache/parity has no browser-use analogue |
| T7 | cache_warmup | n_a | 0 | Yes | 0.000 | 0 | replay/cache/parity has no browser-use analogue |
| T8 | layout_drift | n_a | 0 | Yes | 0.000 | 0 | no browser_use task definition wired in this harness (Hydra-only coverage) |
| T9 | docs_extraction | n_a | 0 | Yes | 0.000 | 0 | no browser_use task definition wired in this harness (Hydra-only coverage) |
| T10 | adapter_parity | n_a | 0 | Yes | 0.000 | 0 | replay/cache/parity has no browser-use analogue |
| T11 | scrape_markdown | False | 3 | Yes | 29.196 | 0 | browser_use via browser_use.ChatGoogle(pinned:gemini-2.5-flash); browser_use.Age |
| T12 | structured_extract | False | 3 | Yes | 20.680 | 0 | browser_use via browser_use.ChatGoogle(pinned:gemini-2.5-flash); browser_use.Age |
| T13 | crawl_pages | True | 13 | Yes | 93.119 | 0 | browser_use via browser_use.ChatGoogle(pinned:gemini-2.5-flash); browser_use.Age |


# Hydra Benchmark Results

**Run ID:** `0b67c878-e26f-448b-a78f-8ce490a59da8`
**Timestamp:** 2026-08-15T19:28:21.935434Z
**Adapter:** crawl4ai
**Mode:** live
**Competitive evidence:** Yes

**Summary:** 7 passed, 0 skipped, 1 failed out of 13 tasks
**Total wall-clock:** 17.42s
**Est. tokens:** 0
**AI-usable coverage:** 7/8 (87.5%)
**No-browser usable coverage:** 0/8 (0.0%)

| Task | Title | Success | Steps | Browser | Wall (s) | Est. Tokens | Notes |
| ---- | ----- | ------- | ----- | ------- | -------- | ----------- | ----- |
| T1 | list_products | True | 1 | Yes | 3.221 | 0 | Crawl4AI AsyncWebCrawler arun() \| two-part success: scorer=True verifier[Reques |
| T2 | extract_price | True | 1 | Yes | 0.996 | 0 | Crawl4AI AsyncWebCrawler arun() \| 3/3 runs passed (pass@1=1, pass@3=1) |
| T3 | crawl_site | True | 3 | Yes | 4.084 | 0 | Crawl4AI manual BFS pages=3 \| 3/3 runs passed (pass@1=1, pass@3=1) |
| T4 | fill_contact | n_a | 0 | Yes | 0.000 | 0 | Crawl4AI extraction/crawl baseline does not cover interactive or Hydra-only repl |
| T5 | replay_repeat | n_a | 0 | Yes | 0.000 | 0 | Crawl4AI extraction/crawl baseline does not cover interactive or Hydra-only repl |
| T6 | trace_replay | n_a | 0 | Yes | 0.000 | 0 | Crawl4AI extraction/crawl baseline does not cover interactive or Hydra-only repl |
| T7 | cache_warmup | n_a | 0 | Yes | 0.000 | 0 | Crawl4AI extraction/crawl baseline does not cover interactive or Hydra-only repl |
| T8 | layout_drift | True | 1 | Yes | 1.294 | 0 | Crawl4AI AsyncWebCrawler arun() drift fixture \| 3/3 runs passed (pass@1=1, pass |
| T9 | docs_extraction | True | 1 | Yes | 1.233 | 0 | Crawl4AI AsyncWebCrawler arun() docs fixture \| 3/3 runs passed (pass@1=1, pass@ |
| T10 | adapter_parity | n_a | 0 | Yes | 0.000 | 0 | Crawl4AI extraction/crawl baseline does not cover interactive or Hydra-only repl |
| T11 | scrape_markdown | True | 1 | Yes | 1.284 | 0 | Crawl4AI scrape-style markdown/links/metadata \| two-part success: scorer=True v |
| T12 | structured_extract | False | 1 | Yes | 1.284 | 0 | Crawl4AI heuristic structured product extraction \| two-part success: scorer=Fal |
| T13 | crawl_pages | True | 3 | Yes | 4.022 | 0 | Crawl4AI manual BFS pages=3 \| two-part success: scorer=True verifier[RequestLog |

