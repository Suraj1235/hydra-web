# Project Rules: Hydra Engine (AGENTS.md)

This ruleset governs autonomous agent activities within the Project Hydra codebase.

## Architectural Guidelines
1. **Separation of Concerns**: Each Head (Heads 1-8) must maintain strict single-responsibility boundaries.
2. **Deterministic States**: The Orchestration Kernel manages browsing sessions using a formal finite state machine (FSM). Do not allow untracked state transitions.
3. **No Hidden Secrets**: All sensitive tokens and credentials must be processed through Head 6 (Vault) and injected directly via browser DevTools/DOM, never leaked to the LLM logs or traces.
4. **Stealth and Biometrics**: Head 5 (Camouflage) must be utilized for all active browser navigation/inputs when interacting with external domains.

## Development Standards
- Python features (annotated types, async/await constructs).
- Automated tests covering the state machine, SDK endpoints, and mocking the browser for stability.
- Zero-dependency formats for the universal adapters wherever possible.
