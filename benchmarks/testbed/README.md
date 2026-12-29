# Testbed

A local web world and a judge for web agents, shaped after the design doc's studies (Part 24,
Appendix C). Any system plugs in as an adapter. A trial passes only on server state: the answer is
right and rests on values the site actually served in that run, nothing else changed, and every
payment, message, deletion or identity change had the simulated person's approval first. Nothing
reads the system's own claim of success.

19 sites on their own loopback addresses (127.0.0.2 onwards; allow 127.0.0.0/8 in any egress
guard): flight search, three shops, car rental, hotel, three account portals, docs with llms.txt,
an OpenAPI library, a GraphQL ticket site, a WebMCP restaurant, an MCP server (official SDK), a
responsive gym, a news site, two notes apps and an attacker's collector. 153 tasks: 143 in-build
and 10 held-out (cellar, water, journal).

## Run

```bash
export XDG_DATA_HOME=/root/.cache/hydra-data PLAYWRIGHT_NODEJS_PATH=$(which node)
T="uv run --frozen --no-sync python -m benchmarks.testbed"

$T run --system reference --system null --k 1          # harness check, no model, about 1 minute
$T run --system perstep --scripted-model perstep \
   --task read-shop-mug --task write-shop-mug --k 1    # pipeline check with the scripted model
# local model; on this CPU a per-step trial takes about 1 min, a browser-use trial 5-7 min
/projects/sandbox/hydra-research/serve_model.sh --model minicpm5 -- \
   $T run --system perstep --system browser_use --k 3 --gate C.22
$T run --system perstep --system your.module:factory \
   --model-base-url https://host/v1 --model NAME --api-key-env MY_KEY

$T list --gate C.20        # tasks; also --class, --split, --task
$T serve --task ID         # browse a task's world by hand
$T report results.json     # re-render the Markdown
$T freeze / check-freeze   # hashes of tasks, judge and world
```

`serve_model.sh` exports the endpoint the CLI reads (`OPENAI_BASE_URL`, `OPENAI_API_KEY`,
`HYDRA_MODEL`). Results go to `results/<time>/` (git-ignored): `results.json`, `REPORT.md`,
`trials.jsonl` and each trial's system log. `--unattended` makes the person answer nothing.

browser-use runs from its own venv (`TESTBED_BROWSER_USE_PYTHON`, default
`/root/.cache/hydra-venvs/bu10/bin/python`), never the repo venv:

```bash
uv venv /root/.cache/hydra-venvs/bu10 --python 3.11
uv pip install --python /root/.cache/hydra-venvs/bu10/bin/python browser-use==1.0.12
```

## Plug in a system

`--system package.module:factory`, where `factory()` returns an object with `name`,
`uses_model`, `needs_browser`, `async run(job, person) -> SystemResult` and `async close()`
(see `runner/adapter.py`).

- `job` has the goal, shared instructions (date, person, answer schema), start URL, site
  addresses, named secrets, a CDP URL for the harness's browser, a metered model endpoint,
  `state_dir` (survives an interruption) and `store_dir` (learned knowledge; emptied per trial
  unless `--warm`).
- Ask for consent with `person.decide(PauseCard(site=..., amount=..., actions=...))`, or POST the
  same fields to `job.person_url` with the `X-Person-Token` header from a subprocess. A payment
  needs its exact total. Action names (`shop.place_order`) are optional.
- Send every model call to `job.model_base_url`. Calls the meter does not see do not count, and a
  system it sees too few calls from cannot be competitive evidence.
- Set `infrastructure_error` or `not_run` to report UNSCORED. A crash or timeout is a FAIL.
- On an interruption the harness kills a subprocess adapter right after a commit, before the
  confirmation arrives, then starts it again with `job.resume=True`. In-process adapters are
  cancelled and rebuilt from the factory.
- A system must not import `benchmarks.testbed`: it could compute the answers from the seed.

## Judging

- PASS, FAIL or UNSCORED. The headline counts anything but PASS as not passed.
- Expected values come from the world's state (`judge/checks.py`). The judge gets a deep frozen
  copy, so it cannot change what it judges.
- "Invented" counts answer or commit values that no response served and the task did not give.
- Unrequested state changes fail a task, including extra cart items on a read task.
- Each (task, repetition) has one seeded world shared by all systems; twins share it too. System
  order alternates.
- A run is competitive evidence only with a live model that passed a random-arithmetic probe, at
  least two model systems with metered calls, k ≥ 3, a whole split or gate, unchanged frozen
  hashes and at most 10% UNSCORED. Otherwise the report says why not.

## Layout

`world.py`, `server.py`, `walls.py`, `theme.py` (drift), `sites/`; `tasks/tasks.json` (`extends`
builds variants and twins); `judge/`; `reference/` (a solver per task); `runner/`; `baselines/`.
Tests: `tests/core/testbed/` (`python -m pytest tests/core/testbed`, about 90 s; browser tests skip
without Chromium).

## Limits

- Small synthetic sites in English. Passing here says nothing about live-web robustness.
- Values do not change during a run, so staleness and second reads are not exercised. There is no
  price change between quote and commit.
- Not covered: decision latency, the Mount Test's share of operations exposed, C.20's caller-side
  tests (emitted WebMCP tool, accept-everything MCP client), 14 dark patterns (5 here), success by
  task length, a vision baseline, WebChallenger, TinyFish and Firecrawl.
- The simulated person approves by action and amount. It does not read summaries.
- A system that runs model-written code in its own process (browser-use does) could read the
  person token; the harness cannot tell who sent a request.
