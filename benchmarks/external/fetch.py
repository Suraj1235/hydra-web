"""Download the two benchmarks' tasks and official scoring code, pinned by revision and SHA-256.

    python -m benchmarks.external.fetch

Nothing is copied into the repository: the files land in ``benchmarks/external/data`` (ignored by git).
WebVoyager is Apache-2.0 (github.com/MinorJerry/WebVoyager, LICENSE). AssistantBench's dataset and
its leaderboard Space, which holds the official scorer, are marked Apache-2.0 on their Hugging Face cards.
"""

from __future__ import annotations

import hashlib
import urllib.request
from pathlib import Path

DATA = Path(__file__).with_name("data")

_WV = "https://raw.githubusercontent.com/MinorJerry/WebVoyager/5a7896738c10bfb8b9edccce6bb0e0411f8ae569/"
_AB = ("https://huggingface.co/datasets/AssistantBench/AssistantBench/resolve/"
       "482cbbc0400f6d048438c4021727f21a10cbff49/")
_SPACE = "https://huggingface.co/spaces/AssistantBench/leaderboard/resolve/6309f9b4d23c6ecdffb3964188574d092093b66e/"
_EVAL = "assistantbench/scorer/evaluation/"

FILES: dict[str, tuple[str, str]] = {
    "webvoyager/WebVoyager_data.jsonl": (
        _WV + "data/WebVoyager_data.jsonl", "69b19fd86c23f1a500244a3724e039aa7ca6a1223d03e11eb10e308d4f11c488"),
    "webvoyager/auto_eval.py": (
        _WV + "evaluation/auto_eval.py", "eb86b5a06e4fca1c483ce9a93812d505b69502d8ed3a6620affe14a188503f98"),
    "assistantbench/dev.jsonl": (
        _AB + "assistant_bench_v1.0_dev.jsonl", "c1abd710b99d6f810e2ce95cb6c43f31828dacd778c9e4d9dd4ddad2eaee6ac4"),
    _EVAL + "evaluator.py": (
        _SPACE + "evaluation/evaluator.py", "7b5bbe444ecd4828b3c305dcf24df54661e286db2e42f2e0086073f72e1436b8"),
    _EVAL + "evaluate_utils/evaluate_dicts.py": (
        _SPACE + "evaluation/evaluate_utils/evaluate_dicts.py",
        "34930249adbb0c207877b6378ab3c6b924218b658a578871033f29ba0141fdfd"),
    _EVAL + "evaluate_utils/evaluate_factory.py": (
        _SPACE + "evaluation/evaluate_utils/evaluate_factory.py",
        "008682e5e37d414cafb59c0948fa9baadb85c9ae04591d4196281de9505d0b28"),
    _EVAL + "evaluate_utils/evaluate_numbers.py": (
        _SPACE + "evaluation/evaluate_utils/evaluate_numbers.py",
        "4b28f2ddc31f29b6679e664d5689d3f5da297c8b7aad1662744be67b518c280c"),
    _EVAL + "evaluate_utils/evaluate_strings.py": (
        _SPACE + "evaluation/evaluate_utils/evaluate_strings.py",
        "ba20e5b5650003ec1191c55b270aa3f4ff049531d283ea5631b24262216ee9fe"),
    _EVAL + "evaluate_utils/utils.py": (
        _SPACE + "evaluation/evaluate_utils/utils.py",
        "401a6f953fc83f338135bf2d16dc7470da84a3d2c9b5fd2ad5c13d35fab474cb"),
}


def fetch(data: Path = DATA) -> None:
    for name, (url, digest) in FILES.items():
        path = data / name
        if not path.exists():
            with urllib.request.urlopen(url, timeout=60) as response:
                body = response.read()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise SystemExit(f"{path} is not the pinned file; delete it and fetch again")


if __name__ == "__main__":
    fetch()
    print(f"{len(FILES)} files verified in {DATA}")
