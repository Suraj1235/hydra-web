# Rivals

Other products and agents, run against the same tasks as Hydra (`proof.md`). Nothing here
changes the testbed's judge, tasks or world.

| System | Where it runs | Model | What it can attempt |
|---|---|---|---|
| `firecrawl_local` | testbed | the study's | read, extract, published reads; the rest is "not run" |
| `cuawright` | testbed | the study's | all tasks |
| `skyvern` | testbed | the study's | all tasks |
| `tinyfish` | live tasks only | TinyFish's own | read only |
| `firecrawl_cloud` | live tasks only | Firecrawl's own | read only |

## Install (once, outside the repo)

```bash
cd /root/.cache/rivals-src
CARGO_HOME=$PWD/cargo-home cargo install firecrawl-local --version 0.1.1 --locked \
  --root /root/.cache/hydra-venvs/firecrawl-local
git clone https://github.com/microsoft/CUAWright.git && git -C CUAWright checkout 35dbcf3
uv venv /root/.cache/hydra-venvs/cuawright --python 3.11
uv pip install --python /root/.cache/hydra-venvs/cuawright/bin/python ./CUAWright
uv venv /root/.cache/hydra-venvs/skyvern --python 3.11
uv pip install --python /root/.cache/hydra-venvs/skyvern/bin/python 'skyvern[server]==1.0.60'
```

Other places: `TESTBED_FIRECRAWL_LOCAL`, `TESTBED_CUAWRIGHT_PYTHON`, `TESTBED_SKYVERN_PYTHON`.

## Run

Commands for the repo venv. `--task` picks tasks from every split; `--class` takes one value only.

```bash
export PLAYWRIGHT_NODEJS_PATH=$(which node)
pick() { python -c "from benchmarks.testbed.runner.taskset import load_tasks
print(' '.join('--task '+t.id for t in load_tasks() if $1))"; }

# the agents, on the proof's tasks (held-out and C.20)
python -m benchmarks.testbed run --system benchmarks.rivals.cuawright_agent:factory \
  --system benchmarks.rivals.skyvern_agent:factory \
  $(pick "t.split=='held_out' or 'C.20' in t.gates") --k 3
# Firecrawl Local, on every read, extract and published task, beside the systems it is compared with
python -m benchmarks.testbed run --system benchmarks.adapters.hydra:factory \
  --system benchmarks.rivals.firecrawl_local:factory \
  $(pick "t.cls in ('read','extract','published')") --k 3
# hosted rivals on the live read tasks; needs TINYFISH_API_KEY, FIRECRAWL_API_KEY
python -m benchmarks.rivals.live --out rivals-live.jsonl
```

Do not add `firecrawl_local` to a study of other classes: its "not run" trials count as
UNSCORED, and more than 10% of those makes a whole study non-competitive.

## How each is set up

- **Firecrawl Local**: `crawl` of the start site (100 pages, robots.txt obeyed) plus `scrape` of
  addresses the goal names, cloud hand-off off, no API key; one model call reads the pages. It
  cannot sign in.
- **CUAWright**: its live local-browser mode on the harness's browser, its chat-completions model
  class (the OpenAI class needs the Responses API). The person and the task's credentials are
  Python names its steps can use; the model sees credential names, not values.
- **Skyvern**: embedded mode, engine `skyvern-3.0`, the testbed hosts added to `ALLOWED_HOSTS`,
  telemetry off. The person is two extra tools of its task agent. A plain task has no secret
  store, so the fixture credentials are in the prompt.

Limits: CUAWright runs model-written Python in its own process. Its environment is emptied of
credentials, but it can read files this user can read, and the person's token: run it only on a
machine or container where that is acceptable.
