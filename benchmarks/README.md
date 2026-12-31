# Benchmarks

- `testbed/`: local sites with tasks and a judge (`python -m benchmarks.testbed --help`). The frozen splits
  are checked with `python -m benchmarks.testbed check-freeze`.
- `adapters/`: Hydra on the testbed. `HYDRA_SCRIPTED_PLANS=benchmarks/adapters/plans` runs hand-written plans
  in place of a model, which checks the wiring and says nothing about a model.
- `rivals/`: other agents on the testbed (see its README).
- `external/`: public benchmark subsets (see its README).
- `live/`: read-only tasks on public sites (see its README).
