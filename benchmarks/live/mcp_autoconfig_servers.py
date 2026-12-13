"""The candidate roster for :mod:`mcp_autoconfig_suite` -- DATA, not code.

Sibling of ``offboard_scenarios.py``: the suite imports this list and does the
same thing to every entry. **There is no per-server code anywhere in the
suite** -- no branch on a server's name, no hand-written arguments, no
special-cased response check. A candidate is a selector string and the
provenance of the claim that it exists; everything else the suite learns by
asking the server.

Why a checked-in roster and not pure discovery: ``discover_mcp_servers()``
sweeps this machine and the official registry, and what it returns changes
every day. A benchmark whose denominator moves cannot show a regression. The
roster is the fixed denominator; ``discovered_from`` records which source
DOES name each entry, and the suite re-runs discovery live and reports any
entry the sources no longer corroborate.

DIVERSITY IS THE POINT. A number built from thirty variations of one template
measures one template. The roster spans, deliberately:

* transports -- stdio and streamable-http (both JSON and SSE framing)
* launchers -- npx (npm registry), uvx (PyPI), a bare command, docker
* auth     -- auth-less, and servers that demand a credential
* size     -- single-tool servers and 26-tool servers
* authors  -- Anthropic/MCP, Hugging Face, Microsoft, Cloudflare, Cognition,
  CoinGecko, Vercel, Linear, Notion, Sentry, Stripe, GitHub, Upstash, Exa,
  Firecrawl, Browserbase, grep.app, idosal, cyanheads, wonderwhy-er, kazuph,
  blazickjp, Rudra-ravi, utensils, nickclyde, and more.

SAFETY (this suite runs unattended): every entry is a server whose catalog the
suite reads and from which it calls ONE tool it has itself classified
read-only via ``mcp_app_bridge._side_effect_from_tool`` plus the suite's own
deny list. Nothing here is expected to mutate a third party's state. Entries
that expose no read-only tool at all are kept ON PURPOSE -- reporting
``no_read_only_tool`` is a real result about a real server, and dropping them
would quietly improve the headline.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class Candidate:
    """One publicly available MCP server to auto-configure end to end."""

    #: Stable id used to filter a run (`python mcp_autoconfig_suite.py A01,B02`).
    id: str
    #: The BARE SELECTOR a human would paste. No config file is written from it.
    #: ``{SAFE_DIR}`` / ``{SAFE_DB}`` are substituted with a suite-owned
    #: scratch path -- the only substitution there is, and it is generic:
    #: any server that takes a filesystem root gets the same one.
    selector: str
    #: Who publishes it. Recorded so "several different authors" is checkable
    #: rather than asserted.
    author: str
    #: Which discovery source names this server, per O4-D3.
    discovered_from: str
    #: What class of coverage this entry is here for.
    coverage: str
    #: Environment bindings the server documents as required. Resolved from the
    #: H6 vault; absent, the server is reported NEEDS_AUTH and never launched.
    env_keys: Tuple[str, ...] = ()


#: Where the roster's claims come from, so ``discovered_from`` is not folklore.
OFFICIAL_REPO = "github.com/modelcontextprotocol/servers"
REGISTRY = "registry.modelcontextprotocol.io"
COMMUNITY = "community (npm/PyPI published, widely used)"

CANDIDATES: Tuple[Candidate, ...] = (
    # -- official servers, stdio via npx (npm resolve-and-pin) --------------
    Candidate("A01", "npx -y @modelcontextprotocol/server-memory",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+npx, auth-less, 9 tools"),
    Candidate("A02", "npx -y @modelcontextprotocol/server-everything",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+npx, auth-less, 13 tools (protocol torture server)"),
    Candidate("A03", "npx -y @modelcontextprotocol/server-filesystem {SAFE_DIR}",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+npx, auth-less, takes a filesystem root argument"),
    Candidate("A04", "npx -y @modelcontextprotocol/server-sequential-thinking",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+npx, SINGLE-tool server"),
    Candidate("A05", "npx -y @modelcontextprotocol/server-github",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+npx, 26 tools, works unauthenticated for public reads"),
    Candidate("A06", "npx -y @modelcontextprotocol/server-puppeteer",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+npx, browser-driving -- kept to prove no_read_only_tool"),
    Candidate("A07", "npx -y @modelcontextprotocol/server-gitlab",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+npx, TOKEN-REQUIRED -- exercises the stdio needs_auth path",
              ("GITLAB_PERSONAL_ACCESS_TOKEN",)),
    Candidate("A08", "npx -y @modelcontextprotocol/server-brave-search",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+npx, KEY-REQUIRED -- never launched without the key",
              ("BRAVE_API_KEY",)),

    # -- official servers, stdio via uvx (PyPI resolve-and-pin) -------------
    Candidate("B01", "uvx mcp-server-time",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+uvx, PyPI registry"),
    Candidate("B02", "uvx mcp-server-fetch",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+uvx, PyPI registry"),
    Candidate("B03", "uvx mcp-server-git",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+uvx, PyPI registry"),
    Candidate("B04", "uvx mcp-server-sqlite --db-path {SAFE_DB}",
              "Anthropic / modelcontextprotocol", OFFICIAL_REPO,
              "stdio+uvx, takes a database path argument"),

    # -- community stdio, npm ----------------------------------------------
    Candidate("C01", "npx -y @upstash/context7-mcp", "Upstash", REGISTRY,
              "stdio+npx, 2 tools, hosted docs index"),
    Candidate("C02", "npx -y @wonderwhy-er/desktop-commander", "wonderwhy-er",
              COMMUNITY, "stdio+npx, 26 tools -- BIG catalog"),
    Candidate("C03", "npx -y @cyanheads/git-mcp-server", "cyanheads", COMMUNITY,
              "stdio+npx, 28 tools, >64 KiB catalog line"),
    Candidate("C04", "npx -y open-meteo-mcp-server", "Rudra-ravi", COMMUNITY,
              "stdio+npx, 17 tools, numeric arguments, >64 KiB catalog line"),
    Candidate("C05", "npx -y @kazuph/mcp-fetch", "kazuph", COMMUNITY,
              "stdio+npx, SINGLE-tool server"),
    Candidate("C06", "npx -y mcp-remote https://mcp.deepwiki.com/mcp",
              "geelen (mcp-remote) + Cognition (deepwiki)", COMMUNITY,
              "stdio-launched BRIDGE to a remote server -- two hops"),
    Candidate("C07", "npx -y @playwright/mcp@latest --headless", "Microsoft",
              REGISTRY, "stdio+npx, ALREADY PINNED selector (@latest dist-tag)"),
    Candidate("C08", "npx -y @sinco-lab/mcp-youtube-transcript", "sinco-lab",
              COMMUNITY, "stdio+npx, single-purpose public reader"),
    Candidate("C09", "npx -y @antv/mcp-server-chart", "AntV / Ant Group",
              REGISTRY, "stdio+npx, large generated tool catalog"),
    Candidate("C10", "npx -y time-mcp", "yokingma", COMMUNITY,
              "stdio+npx, tiny auth-less utility server"),

    # -- community stdio, PyPI ---------------------------------------------
    Candidate("D01", "uvx duckduckgo-mcp-server", "nickclyde", COMMUNITY,
              "stdio+uvx, 2 tools, live web search"),
    Candidate("D02", "uvx mcp-server-calculator", "wrtnlabs", COMMUNITY,
              "stdio+uvx, SINGLE-tool server"),
    Candidate("D03", "uvx arxiv-mcp-server", "blazickjp", COMMUNITY,
              "stdio+uvx, 14 tools"),
    Candidate("D04", "uvx wikipedia-mcp", "Rudra-ravi", COMMUNITY,
              "stdio+uvx, 22 tools"),
    Candidate("D05", "uvx mcp-nixos", "utensils", COMMUNITY,
              "stdio+uvx, 2 tools"),
    Candidate("D06", "uvx mcp-simple-arxiv", "andybrandt", COMMUNITY,
              "stdio+uvx, second independent arXiv implementation"),

    # -- a bare command and a container: the other two launch classes -------
    # NOT third-party, and deliberately so: every OTHER launch class has a
    # published server behind it, but a bare-command server cannot be named in
    # a checked-in roster without a machine-specific absolute path. This entry
    # exercises the third ``LaunchIntent`` kind (``command`` -- nothing to pin,
    # trust hashes the artifact directly) against the repo's own stdlib-only
    # fixture. It is excluded from the third-party author count.
    Candidate("E01", "{PYTHON} {REPO}/benchmarks/targets/mcp-fixture-app/server.py",
              "Hydra ACI (own fixture, NOT third-party)", "workspace",
              "stdio via a BARE COMMAND -- no package launcher, nothing to pin"),
    Candidate("E02", "docker run -i --rm mcp/fetch", "Docker MCP catalog",
              COMMUNITY, "stdio via a CONTAINER -- fourth launch class"),

    # -- remote streamable-http, auth-less ---------------------------------
    Candidate("F01", "https://mcp.deepwiki.com", "Cognition / Devin", REGISTRY,
              "remote, SSE framing, admitted from a BARE ORIGIN"),
    Candidate("F02", "https://huggingface.co/mcp", "Hugging Face", REGISTRY,
              "remote, JSON framing"),
    Candidate("F03", "https://gitmcp.io/docs", "idosal", COMMUNITY,
              "remote, generic documentation proxy"),
    Candidate("F04", "https://gitmcp.io/modelcontextprotocol/servers", "idosal",
              COMMUNITY, "remote, per-repository endpoint (dynamic catalog)"),
    Candidate("F05", "https://docs.mcp.cloudflare.com/mcp", "Cloudflare",
              REGISTRY, "remote, 2 tools"),
    Candidate("F06", "https://learn.microsoft.com/api/mcp", "Microsoft",
              REGISTRY, "remote, 3 tools, non-/mcp path"),
    Candidate("F07", "https://mcp.api.coingecko.com/mcp", "CoinGecko", REGISTRY,
              "remote, public market-data server"),
    Candidate("F08", "https://mcp.grep.app", "Vercel (grep.app)", COMMUNITY,
              "remote, SINGLE-tool server"),
    Candidate("F09", "https://mcp.exa.ai/mcp", "Exa", REGISTRY,
              "remote, admits without auth -- proves the CALL check has teeth"),
    Candidate("F10", "https://mcp.firecrawl.dev/mcp", "Firecrawl", REGISTRY,
              "remote, admits without auth -- proves the CALL check has teeth"),
    Candidate("F11", "https://mcp.browserbase.com/mcp", "Browserbase", REGISTRY,
              "remote, session-allocating -- kept to prove no_read_only_tool"),

    # -- remote, credential-walled: the NEEDS_AUTH class -------------------
    Candidate("G01", "https://mcp.linear.app/mcp", "Linear", REGISTRY,
              "remote, OAuth-walled"),
    Candidate("G02", "https://mcp.notion.com/mcp", "Notion", REGISTRY,
              "remote, OAuth-walled"),
    Candidate("G03", "https://mcp.sentry.dev/mcp", "Sentry", REGISTRY,
              "remote, OAuth-walled"),
    Candidate("G04", "https://mcp.stripe.com", "Stripe", REGISTRY,
              "remote, key-walled"),
    Candidate("G05", "https://api.githubcopilot.com/mcp/", "GitHub", REGISTRY,
              "remote, token-walled"),
    Candidate("G06", "https://mcp.context7.com/mcp", "Upstash", REGISTRY,
              "remote, key-walled (the stdio twin of C01)"),
    Candidate("G07", "https://mcp.atlassian.com/v1/sse", "Atlassian", REGISTRY,
              "remote, legacy /sse path, OAuth-walled"),
    Candidate("G08", "https://mcp.vercel.com", "Vercel", REGISTRY,
              "remote, OAuth-walled, endpoint negotiated from a bare origin"),
    Candidate("G09", "https://mcp.neon.tech/mcp", "Neon", REGISTRY,
              "remote, OAuth-walled"),
)


def candidates_by_id() -> dict:
    return {item.id: item for item in CANDIDATES}


__all__ = ["CANDIDATES", "Candidate", "candidates_by_id"]
