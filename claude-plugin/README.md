# Hydra ACI plugin

One plugin bundle gives **Codex Desktop** and **Claude Code** Hydra's MCP tools
and the `hydra-operator` skill. Both hosts load the same files.

## Prerequisite

Hydra requires Python 3.11-3.13. Install the checkout into the Python
environment your host can reach:

```bash
python -m pip install -e ".[browser]"
python -m hydra_aci install-browser
```

`launcher.py` starts `python -m hydra_aci mcp` with that Python. If the package
is not importable there, it looks for an installed `hydra-mcp` command. It does
not invoke a shell, interpolate environment values, or print credentials.

## Grant sites and set a model

The server lets its caller use only the sites you name. Add them to
`.mcp.json`, after the launcher:

```json
"args": ["./launcher.py", "--site", "https://example.com/"]
```

Add `"--writes"` to let the agent prepare changes; you still approve each one on
Hydra's own screen. The model comes from `HYDRA_LLM_BASE_URL` and
`HYDRA_LLM_API_KEY` in the host's environment; without them the server does not
start.

To configure a harness without the plugin, run
`hydra connect install claude-code --site https://example.com/`.

## Codex Desktop

From the repository root, register this repository marketplace once and add
the plugin:

```bash
codex plugin marketplace add .
codex plugin add hydra-aci@hydra-aci
```

Restart Codex Desktop or open a new task after installation.

## Claude Code

Point Claude Code's plugin marketplace or plugin loader at the `claude-plugin/`
directory. Claude Code discovers `.claude-plugin/plugin.json`, `.mcp.json` and
the skill.
