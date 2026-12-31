# Third-party web benchmarks

WebVoyager (36 tasks, 9 live sites) and AssistantBench (15 dev-set tasks, open web), run for Hydra and
browser-use 1.0.12 with the same model, start page, words and 600 s limit. One run each.

| | tasks | score | licence |
|---|---|---|---|
| [WebVoyager](https://github.com/MinorJerry/WebVoyager) | indices 0, 10, 20, 30 of each kept site | its judge prompt, one final screenshot, run by the hosted model | Apache-2.0 |
| [AssistantBench](https://assistantbench.github.io/) | dev set after 3 pilots, every 2nd | its leaderboard's `question_scorer`, unchanged | Apache-2.0 |

`subsets.py` holds the rule and the sites left out, `common.py` the words both systems get and how
approval cards are answered. Numbers are not comparable with published ones: the judge model, subset
and time limit differ.

## Run

Needs browser-use in its own virtual environment (`TESTBED_BROWSER_USE_PYTHON` names its python) and a model in
`OPENAI_BASE_URL`, `OPENAI_API_KEY`, `HYDRA_LLM_BASE_URL`, `HYDRA_LLM_API_KEY` and `HYDRA_MODEL`. browser-use runs
model-written code, so keep secrets outside anything it can read.

```bash
export XDG_DATA_HOME=/root/.cache/hydra-data PLAYWRIGHT_NODEJS_PATH=$(which node)
uv run --frozen --no-sync python -m benchmarks.external.fetch      # tasks and scorers, pinned by SHA-256
R=results/external
uv run --frozen --no-sync python -m benchmarks.external.run --out $R --jobs 6
```

One call is one chunk: it runs `--jobs` tasks at once, starts none that could outlast
`--chunk-seconds` (1650), and stops at `--max-usd` (30). Run the same command until it prints
`nothing left to start`; scored tasks are skipped and infrastructure failures are run again. Give the
shell call 30 minutes.

Output in `--out`: `results.jsonl` (one line per task and system: success, score, seconds, model calls,
tokens, USD, answer, cards, commit), `summary.md`, and `runs/` with each log and final screenshot.

```bash
uv run --frozen --no-sync python -m benchmarks.external.report $R                           # the summary again
uv run --frozen --no-sync python -m benchmarks.external.run --pilot --task "Apple--1" ...  # outside the subsets
uv run --frozen --no-sync python -m benchmarks.external.precheck --out /some/dir           # bot walls
uv run --frozen --no-sync python -m pytest benchmarks/external -q                          # tests
```
