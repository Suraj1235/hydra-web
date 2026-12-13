# Using Hydra with OpenClaw

Register Hydra as a stdio MCP server inside OpenClaw so Hydra's mounted web
capability catalog becomes available to your OpenClaw agent.

> **Verify before relying on this.** OpenClaw's config is agent-scoped and evolves;
> the structure below is taken from the official
> [configuration reference](https://docs.openclaw.ai/gateway/config-tools)
> (checked 2026-06), but confirm the exact path for your version.

---

## Canonical Capability Path

The preferred OpenClaw integration is MCP: call `hydra_mount`, inspect the
returned capabilities or `hydra://session/current/capabilities`, then call
`hydra_call_tool` with a canonical capability id, namespaced capability name,
or original tool name. For direct SDK usage, import
`hydra_aci.adapters.openclaw.OpenClawAdapter` and call
`adapter.from_capabilities(result["capabilities"])` on the catalog returned by
`compile()`, `mount()`, or `refresh()`. The adapter emits OpenAI-compatible
function tools plus redaction-safe `hydra_meta` provenance.

---

## Prerequisites

1. Clone and install Hydra:

   ```bash
   git clone https://github.com/Suraj1235/Hydra-aci
   cd Hydra-aci
   pip install -e .
   playwright install chromium
   ```

2. (Recommended) Create a persistent credential-vault key — a base64-encoded
   32-byte key:

   ```bash
   python -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"
   ```

   Store the output as `HYDRA_VAULT_KEY` in your environment. Without it the vault
   runs in-memory and credentials are lost when the server restarts.

---

## Configure

OpenClaw defines MCP servers per-agent under the `mcp.servers` key. The agent
config is a **JSON5** file (comments and trailing commas allowed) at:

```
~/.openclaw/agents/<agentId>/agent.json
```

For a new config file, strict JSON file, or common JSON5-style file with
comments, simple unquoted keys, and trailing commas, use `hydra-connect`:

```bash
hydra-connect install openclaw --config ~/.openclaw/agents/<agentId>/agent.json
```

`hydra-connect` rewrites the updated file as strict JSON after installing Hydra.
For manual setup, add Hydra as a stdio server:

```json5
{
  mcp: {
    servers: {
      hydra: {
        command: "python",
        args: ["-m", "hydra_aci.mcp_server"],
        // env is forwarded to the child process; use it for the vault key:
        env: { HYDRA_VAULT_KEY: "<your-base64-32-byte-key>" },
      },
    },
  },
}
```

If OpenClaw spawns a different Python than the one Hydra is installed in, point
`command` at the explicit interpreter path (e.g.
`"/path/to/venv/bin/python"`), or use the `hydra-mcp` console script if it is on
OpenClaw's PATH.

Configured MCP servers are exposed as plugin-owned tools under the `bundle-mcp`
plugin id, so allow `bundle-mcp` (or a Hydra-specific glob) in the agent's tool
allowlist if you use one.

---

## Verify it works

1. Restart OpenClaw (or reload the agent) so the new `mcp.servers` entry is picked up.
2. Confirm Hydra's tools appear in the agent's available tools (look for the
   `navigate` tool and, after navigating, the page-specific JIT tools).
3. Smoke test:
   > "Use Hydra to navigate to https://example.com and tell me the page title."

---

## Gotchas

- **stdio transport.** Hydra speaks stdio MCP; wire it as a `command`/`args`
  server as above (not an HTTP endpoint).
- **Single browser session.** Hydra runs one browser session per server process;
  all tool calls in a session share it. Call `navigate` first.
- **Agent-scoped config.** The server is defined under a specific `<agentId>`.
  If you run multiple OpenClaw agents, add the entry to each agent that needs Hydra.
- **PATH for the console script.** `hydra-mcp` only works if it is on the PATH
  OpenClaw uses to spawn children; when in doubt use `python -m hydra_aci.mcp_server`.

---

## Sources

- [OpenClaw — Configuration: tools and custom providers](https://docs.openclaw.ai/gateway/config-tools)
- [OpenClaw — Configuration reference](https://docs.openclaw.ai/gateway/configuration-reference)

*Core config path, format, and the `mcp.servers` structure are taken from the
official docs above. Confirm the exact `agent.json` location for your OpenClaw
version before relying on this in production.*
