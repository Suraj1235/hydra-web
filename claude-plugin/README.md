# Hydra ACI plugin

One plugin bundle exposes Hydra's structured-first web runtime to **Codex
Desktop** and **Claude Code**. Both hosts load the same operator skill and the
same stdio MCP server; there is no second implementation to configure or keep
in sync.

## Prerequisite

Hydra requires Python 3.11-3.13. Install the checkout into the Python
environment your host can reach:

```bash
python -m pip install -e ".[browser,mcp]"
python -m hydra_aci install-browser
```

The relative `launcher.py` first uses that active Python environment. If the
package is not importable there, it looks for an installed `hydra-mcp` console
script. It does not invoke a shell, interpolate environment values, or print
credentials. If Codex or Claude reports that `python` itself is unavailable,
install Python 3.11-3.13 and restart the host.

## Codex Desktop

From the repository root, register this repository marketplace once and add
the plugin:

```bash
codex plugin marketplace add .
codex plugin add hydra-aci@hydra-aci
```

Restart Codex Desktop or open a new task after installation. The plugin exposes
the Hydra MCP tools and the `hydra-operator` skill.

## Claude Code

Point Claude Code's plugin marketplace or plugin loader at the
`claude-plugin/` directory. Claude Code discovers `.claude-plugin/plugin.json`,
the shared `.mcp.json`, and the same operator skill used by Codex Desktop.

## Operating modes

- Use `hydra_run` for a goal-first request. Its `target` is optional.
- Use `hydra_mount`, `hydra_inspect_session`, `hydra_call_tool`, and
  `hydra_refresh` when the harness should control the mounted session.
- Use `hydra_execute` when both a target and goal are already known.

Hydra prefers existing MCP/API/spec surfaces, embedded application data,
observed network calls, and static extraction before escalating to browser
interaction. A successful call is not automatically a successful goal: the
operator skill requires verifier evidence before reporting completion.

When Hydra returns `pending_human`, keep the session identifier intact and
return control to the user. A financial or destructive action can only be
approved by the user on Hydra's approval page (opened in their browser or printed
for them); `hydra_approve` continues after they have, or cancels. Do not ask the
user to place passwords, MFA values, or payment details in model-visible tool
arguments.

## Troubleshooting

Run these from the same Python environment used for installation:

```bash
python -m hydra_aci.connect doctor --json
python -m hydra_aci.connect verify codex --session-smoke --json
```

The doctor command distinguishes a configured entry from an MCP process that
actually initializes and lists tools.
