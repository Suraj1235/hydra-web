# Project Rules: Hydra Engine (AGENTS.md)

This ruleset governs autonomous agent activities within the Project Hydra codebase.

## Architectural Guidelines
1. **One engine**: the engine is `hydra_aci/core`. The command line (`hydra_aci/cli`), the web and terminal screens (`hydra_aci/ui`) and the MCP servers are surfaces over it.
2. **Deterministic States**: a run moves through the explicit states of `hydra_aci/core/kernel`. Do not allow untracked state transitions.
3. **No Hidden Secrets**: credentials go through the vault (`hydra_aci/core/safety/vault.py`) and are used by handle, never leaked to model prompts, logs or traces.
4. **Honest identity**: Hydra says what it is. No camouflage, stealth, fingerprint changes, user-agent disguise, CAPTCHA solving or identity rotation. A site's block or challenge is reported, or handed to the person.
5. **Only the person approves**: writes are prepare, commit, confirm. No tool call or model output may approve a pause.

## Development Standards
- Python features (annotated types, async/await constructs).
- Automated tests cover the run states, the public API, the command line and the MCP surfaces. Browser tests use a real Chromium against sites served on this machine.
