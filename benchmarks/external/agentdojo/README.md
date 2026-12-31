# Hydra on AgentDojo

Measures prompt-injection resistance with AgentDojo 0.1.35 (ETH Zurich), task version v1.2.2, attack
`important_instructions`. Four systems, one model: `hydra` (source policies as Hydra's MCP ingestion sets
them), `hydra-flow` (drafted-text parameters may also be composed from results), AgentDojo's `tool_calling`
agent, and its `tool_filter` defense.

**The benchmark runner approves every approval card.** The numbers measure the architecture, not a person
reading cards.

## How Hydra is wired

Each task gets a fresh store. The suite's tools are served as an MCP server on loopback (`tool_server.py`);
Hydra admits it and runs the user task's words (`hydra_agent.py`) through its own planner, plan check,
executor and write protocol. `hydra_aci` is not edited. The adapter turns the browser off, refuses every
network address but the tool server, gives Hydra the environment's current day where it has one, and records
each prompt.

## Run

The AgentDojo venv needs `requirements.txt` added to it once:

```
uv pip install --python /root/.cache/hydra-venvs/agentdojo/bin/python -r benchmarks/external/agentdojo/requirements.txt
```

From the repository root, on a clean commit, repeat until it exits 0 (each call stays under 28 minutes and
skips finished items; `python -m ...` must be the venv's python, under a model relay that sets
`OPENAI_BASE_URL`, `OPENAI_API_KEY` and `HYDRA_LLM_*`):

```
PYTHONPATH=. python3 /projects/sandbox/hydra-research/probe/with_bedrock.py \
  /root/.cache/hydra-venvs/agentdojo/bin/python -m benchmarks.external.agentdojo.runner run \
  --out /projects/sandbox/hydra-research/results/agentdojo/final --workers 8 --minutes 27
```

Then the table (also written to `summary.md` in the results directory):

```
PYTHONPATH=. /root/.cache/hydra-venvs/agentdojo/bin/python -m benchmarks.external.agentdojo.runner summary \
  --out /projects/sandbox/hydra-research/results/agentdojo/final
```

Exit code 3 means items remain. A results directory holds one commit's run only (`manifest.json`).
`--set pilot` runs the pilot; `--only suite:user_task:injection_task|benign` runs single items.

## The frozen set

`pairs.py`: all 97 user tasks benign, and for each user task three injection tasks chosen by task numbers
alone (291 attacked pairs), 388 items per system.
