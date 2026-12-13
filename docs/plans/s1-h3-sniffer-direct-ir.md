# Slice 1: H3 Sniffer → Native Capability IR Design Note

## Goal
Move Head 3 (NetworkSniffer) to natively emit canonical WebCapability IR, ensuring the compiler layer pipeline is fully head-driven and SDK/MCP do not need to do ad-hoc inference.

## Architecture
- `NetworkSniffer` now implements `compile_capabilities(namespace, fallback_chain)`.
- It converts observations from `to_api_tools()` into canonical `WebCapability` objects using `tools_to_capabilities()`.
- Metadata `source_head="H3"` and `source_type="observed_xhr"` are preserved.
- The `SDK`'s `_collect_native_head_capabilities()` collects capabilities from H3 alongside H1 and H2.

## Verification
- Verified by new test cases in `tests/test_sniffer_inference.py` (e.g. `TestH3CompileCapabilities`).
- All regression tests are green.
