# What a human must do before the first MCP tool call

O4's competitive claim is that Hydra is the first AI framework that skips the manual
MCP-config step. **That is a claim about other people's software, so it cannot be
asserted — it has to be measured**, the same way the browser-use comparison was. This file
records, per framework, exactly what a human must do before that framework can make its
first MCP tool call, quoted from the vendor's own documentation.

**If a framework already auto-configures, this file says so plainly.** An over-claimed
first is worth less than a true second, and this repo has been burned by over-reporting
twice.

## Method

Each row is verified against the vendor's own published instructions, fetched live and
quoted. A row is only marked VERIFIED when the literal setup steps were read; anything
else is marked UNVERIFIED and must not be counted toward the claim.

Measured 2026-08-14.

## The table

| framework | human steps before the first tool call | auto-discovery? | status |
|---|---|---|---|
| **Claude Desktop** | Settings → Developer → **Edit Config**; hand-write `mcpServers` JSON at `%APPDATA%\Claude\claude_desktop_config.json` (macOS `~/Library/Application Support/Claude/…`); paths must be **absolute** ("Replace `username` with your actual computer username"); then **"completely quit Claude Desktop and restart it"** | **No** | VERIFIED |
| **LangChain / LangGraph MCP adapters** | Write code naming every server: `MultiServerMCPClient({"math": {"command": "python", "args": [...], "transport": "stdio"}, "weather": {"url": "…", "transport": "http"}})` then `await client.get_tools()` | **No** — "No configuration file scanning, environment variable detection, or server registry lookup is mentioned anywhere" | VERIFIED |
| **Claude Code** | `claude mcp add <name> <commandOrUrl> [args...]` — the human names the server, its transport and any headers/env: `claude mcp add --transport http sentry https://mcp.sentry.dev/mcp`, `claude mcp add my-server -e API_KEY=xxx -- npx my-mcp-server` | **No** | VERIFIED — **measured on this machine**, not just documented: `~/.claude.json` top-level `mcpServers` is `{}` and **0 of 9** projects carry any. Nothing was ever discovered. |
| **Cursor** | Hand-write `~/.cursor/mcp.json` (global) or `.cursor/mcp.json` (project) with `command`/`args`/`url`/`env`; or one-click install from the marketplace, which still requires picking a named entry | **No** — "There is no mention of Cursor automatically discovering or registering servers the user did not explicitly name or approve" | VERIFIED |
| **Cline** | Hand-write `~/.cline/mcp.json` (CLI) or use the IDE extension's MCP settings UI; local servers need `command`/`args`, remote need `url`/`headers`; then "test one tool call" to confirm | **No** — "no automatic discovery of servers the user did not name"; "all servers require explicit manual configuration" | VERIFIED |
| **OpenAI Agents SDK** | Construct every server in code: `MCPServerStdio(...)` / `MCPServerStreamableHttp(name=…, params={"url": …, "headers": {…}})`. `HostedMCPTool` needs less wiring but still requires an explicit `server_label` and `server_url` | **No** | VERIFIED |
| **mcp-agent** | Create `mcp_agent.config.yaml` listing every server under `mcp.servers` with `command`/`args`; or pass `server_names=["fetch", "filesystem"]` to `Agent`, which "still requires prior configuration or explicit naming" | **No** | VERIFIED |
| **Goose** | `goose configure` → "Add Extension", or the Desktop UI, or a hand-written entry in `~/.config/goose/config.yaml` (`extensions: github: {cmd: npx, args: [...], enabled: true}`) | **No** — but the closest of the eight: "Goose may suggest extensions based on task requirements, but only from a central directory or those already known to the system." A suggestion the human must still act on. | VERIFIED — docs had moved to `goose-docs.ai` (repo now `aaif-goose/goose`), which is why every `block.github.io/goose/docs/*` URL 404s |

## What Hydra does, measured the same day

From `benchmarks/live/live_guard.py`, run with **`PYTHONPATH` unset and no HYDRA switches**:

```
[PASS] mcp/a bare SDK on a clean machine finds servers with no env var set:
       empty home + zero HYDRA switches -> 60 registry server(s) in 5.8s
       (ctor 1.92s, bridge 60/60), provenance registry.modelcontextprotocol.io/v0/servers

[PASS] mcp/auto-admits an unpinned selector with zero config file:
       @modelcontextprotocol/server-memory -> @modelcontextprotocol/server-memory@2026.7.4
       (npm, sha512-D+NNzChsOHN72y58n...); DeepWiki negotiated at
       https://mcp.deepwiki.com/mcp (streamable-http, 3 tools) from a BARE ORIGIN;
       walled server NEEDS_AUTH over 7 vault keys, 0 configured

[PASS] mcp/a bare selector becomes a CALLED read-only tool with no config file:
       bare selector -> time-mcp@1.0.6 -> 6 tools -> CALLED current_time ->
       '{"content": [{"type": "text", "text": "Current UTC time is 2026-08-14 05:28:35…'
```

No config file was written by a human in any of those.

## The honest position on the claim

**Eight of eight verified. Every one requires the human to name each server, and NOT ONE
has any automatic discovery.**

The eight span three independent designs, which is what makes the result worth something —
it is not one architecture's quirk:

* **Config-file clients** — Claude Desktop, Cursor, Cline, Goose, Claude Code. A human
  writes JSON/YAML (or runs an `add`/`configure` command that writes it) naming the
  command, args, transport and env. Claude Desktop additionally demands absolute paths and
  a full application restart.
* **Programmatic SDKs** — LangChain/LangGraph, OpenAI Agents SDK. Every server is
  constructed in code. This is *more* explicit than a config file, not less: the server
  list is compiled into the program.
* **Declarative agent configs** — mcp-agent. A `mcp_agent.config.yaml` lists servers; the
  `server_names=[...]` shortcut "still requires prior configuration or explicit naming".

Across all three the answer is identical: **the human must already know which server they
want, and say so.** That is precisely the step O4 removes.

### The nearest miss, recorded rather than glossed

**Goose comes closest and still does not cross the line.** Its docs say it "may suggest
extensions based on task requirements, but only from a central directory or those already
known to the system." That is a *suggestion to a human who must then act on it* — not a
framework configuring a server and calling its tool unattended. It is the only competitor
with any notion of proposing an unnamed server, and it is worth watching.

### What may now be said, and what may not

**MAY be said:** across eight frameworks spanning GUI clients, agent SDKs and declarative
configs, none discovers, admits and calls an MCP server the human did not name — and Hydra
does, measured the same day, with `PYTHONPATH` unset and zero HYDRA switches.

**MAY NOT be said:** "the first framework in existence". This measures eight named
frameworks on one date, not every framework that exists. The honest phrasing is *"of the
eight frameworks measured, none does this"* — which is a checkable statement, where "first
ever" is not.

**Re-measure before repeating it.** These are competitors' shipping products and any of
them could add discovery in a release; Goose is the likeliest. A claim about someone else's
software has a shelf life. Goose's docs moved hosts between this file's first draft and its
completion, which is exactly how fast this surface changes.
