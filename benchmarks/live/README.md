# Live web tasks

Public read-only tasks (`tasks.py`), each checked against an answer derived at run time.

    python -m benchmarks.live.run --check-only
    HYDRA_LLM_THREADS=4 handoff/serve_model.sh --model qwen3.5-4b -- bash -c \
      'HYDRA_LLM_BASE_URL=$OPENAI_BASE_URL HYDRA_LLM_API_KEY=$OPENAI_API_KEY HYDRA_LLM_MODEL=$HYDRA_MODEL \
       python -m benchmarks.live.run --out results.jsonl'

Hydra identifies as itself, obeys robots.txt, keeps to one request a second per host and cannot write.
PyPI's JSON pages are not used: pypi.org/robots.txt disallows `/pypi/*/json`.
