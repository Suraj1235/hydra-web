# Live capability suites

Three suites measure what Hydra can actually do on the real web. They are in
version control because a measurement you cannot reproduce from a clean checkout
is not a measurement — these previously lived in a scratchpad directory and the
numbers below could not be re-derived by anyone, including their author.

| suite | tasks | what it is for |
|---|---|---|
| `realworld_suite.py` + `realworld_scenarios.py` | 14 | the **board**: one axis per capability, no two failing for the same reason |
| `offboard_suite.py` + `offboard_scenarios.py` | 12 | the **held-out set**: different sites, written to catch overfitting to the board |
| `mcp_autoconfig_suite.py` + `mcp_autoconfig_servers.py` | 50 | the **tool-server** side: can Hydra auto-configure a real public MCP server from a bare selector and actually CALL one of its tools? |
| `../realsite_board.py` | 29 | broader classes: forms, upload/download, checkout, navigation |

### `mcp_autoconfig_suite.py`

Needs **no driver LLM** — it exercises `mcp_discovery` → `mcp_admission` →
`mcp_client` directly, so there is no model in the loop to be degraded. It does
need `npx`, `uvx` and network egress.

A **handshake is not a pass.** Every candidate is scored on a read-only tool
being *called* and the response being judged, so a server that connects, lists
26 tools and then errors on every call is recorded `FAIL` and named. Two roster
entries admit without credentials specifically so that check has live teeth.

Five buckets, never merged: `PASS`, `FAIL` (ours), `NEEDS_AUTH`,
`NO_READ_ONLY_TOOL`, `ENVIRONMENTAL` (theirs). The headline is
**PASS of REACHABLE**, where reachable is `PASS + FAIL`.

```bash
cd benchmarks/live
python mcp_autoconfig_suite.py            # the whole roster, ~35 min
python mcp_autoconfig_suite.py A01,F01    # ids are positional, comma-separated
```

It **refuses to start** below 2 GiB free on the launcher cache drive. That is
not fussiness: `npx`/`uvx` filled this machine's system drive twice mid-run and
uv's "Failed to write to the client cache" is indistinguishable, in a results
file, from a dead upstream server. Run it in id batches if the floor cannot be
met at once, and clear the npm/uv caches between batches.

## Running

```bash
cd benchmarks/live
python realworld_suite.py R05_api_when_walled,R02_deep_page_read
python offboard_suite.py OB03_unit_derivation_gib
```

Use **full scenario ids**. A bare prefix like `R01` matches nothing and the runner
reports `0/0 passed` having done no work — if you see `0/0`, that is the cause.

Results append to `realworld_results.jsonl` / `offboard_results.jsonl` beside the
suite, or to `$HYDRA_BENCH_OUT`.

Requires a real driver LLM (`GEMINI_API_KEY`, read from the environment or the
Windows registry). The runner aborts if none is available: a driverless run does
not fail honestly — it returns page dumps at `steps=1` and a lenient checker
happily passes them.

## Rules that exist because breaking them cost real time

**Run serially.** Never two suites at once, and never a suite beside a `pytest`
run. Parallel browser launches exhaust process creation on the reference box and
corrupt results.

**Never edit `hydra_aci/` while a suite is running.** Later batches then execute
different code than earlier ones. This silently contaminated a board mid-session;
the giveaway was one axis showing output that only the new code could produce.

**Never judge an axis from a single run.** Several axes are genuinely variable.
Recording a one-sample result as a baseline produced a false "regression" that
cost five disproved hypotheses before a two-run re-check at the same commit
showed the axis had been failing there all along.

## The held-out rule

The board is **used**: fixes are written against it, so its score measures
progress, not generality.

The off-board set is **held out**: no fix may be authored against a specific
off-board failure without that scenario being retired from the held-out set. The
moment you start fixing against it, it becomes a second board.

The gap between them is the number that matters. At the time of writing:

```
board      10 / 14      (71%)
off-board   3 / 12      (25%)
```

That gap is the finding — fixes had been fitted to the sample. A board score is
only credible when the held-out score tracks it.

When the held-out set has been used up, author a fresh one and never run it until
the next phase exit.
