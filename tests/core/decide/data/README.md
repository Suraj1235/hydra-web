# Labelled sets of the decision layer

Scored by `tests/core/decide/evalsets.py`:

```bash
uv run --frozen --no-sync python -m tests.core.decide.evalsets dev   # or heldout
```

`dev` sets drove the rules. `heldout` and `heldout2` were written after the rules
were frozen and run once before any change. Those blind first-run figures are the
honest estimate of the layer on new wording:

| Measure | heldout (first run) | heldout2 (first run) |
|---|---|---|
| Goal inputs, precision / recall | .890 / .875 (45 goals) | .986 / .947 (27 goals) |
| Write intent, exact | .792 (24), no unasked write permitted | .800 (15), no unasked write permitted |
| Shortlist, e5, complete@20 / recall@20 | .939 / .955 (33 goals, 73 commands) | not rewritten |
| Shortlist, no model, complete@20 | .818 | not rewritten |
| Grounding, precision / coverage | .941 (1 wrong bind) / .696 (30) | 1.0 / .778 (24), no wrong bind |
| Loop chooser | | .733 (15) |
| Page state | | .867 (15) |
| Choice from facts, precision | | .889 (1 wrong pick, 12) |
| Done check | | 1.0 (12) |

The misses of each blind run were then fixed by category (not case by case), so
these sets are regression floors now. Accuracy on the web itself is unmeasured:
all cases are written by the layer's author, not collected from sites or people.
