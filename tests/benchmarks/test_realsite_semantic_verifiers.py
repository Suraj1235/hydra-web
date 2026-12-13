from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest


def _load_board():
    path = Path(__file__).parents[2] / "benchmarks" / "realsite_board.py"
    spec = importlib.util.spec_from_file_location("_realsite_board_semantics", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


board = _load_board()


@pytest.mark.parametrize(
    "answer",
    [
        (
            "A new array formed by applying a given callback function to each "
            "element of the array, then flattening the result by one level."
        ),
        "It returns a new array by mapping a callback over the elements and flattening one level.",
    ],
)
def test_c7_accepts_callback_or_mapping_plus_flattening_semantics(answer):
    ok, evidence = asyncio.run(board.verify_c7(answer, {}))

    assert ok is True, evidence


@pytest.mark.parametrize(
    "answer",
    [
        "The array is flat and a map is useful.",
        "It returns a flattened array.",
        "Callbacks are functions used by array methods.",
    ],
)
def test_c7_rejects_keyword_stuffing_or_incomplete_explanations(answer):
    ok, _ = asyncio.run(board.verify_c7(answer, {}))

    assert ok is False


def test_c7_rejects_negated_callback_application():
    answer = "It does not apply the callback to each array element, then flattens the array."

    ok, _ = asyncio.run(board.verify_c7(answer, {}))

    assert ok is False


@pytest.mark.parametrize(
    "answer",
    [
        (
            "Sorted data is processed faster because its predictable branch pattern lets "
            "the CPU's branch predictor succeed, while random data causes frequent branch "
            "mispredictions and costly pipeline flushes."
        ),
        (
            "Sorting makes the condition predictable, so branch prediction works well; "
            "random input is slower because the CPU must recover from failed predictions."
        ),
    ],
)
def test_c12_accepts_branch_predictor_and_prediction_wording(answer):
    ok, evidence = asyncio.run(board.verify_c12(answer, {}))

    assert ok is True, evidence


@pytest.mark.parametrize(
    "answer",
    [
        "Modern CPUs have a branch predictor.",
        "Sorted arrays make binary search possible.",
        "Random input is slower because memory allocation is expensive.",
    ],
)
def test_c12_rejects_unrelated_or_incomplete_answers(answer):
    ok, _ = asyncio.run(board.verify_c12(answer, {}))

    assert ok is False


def test_c12_rejects_inverted_sorted_random_performance_claim():
    answer = (
        "Sorted input is slower because branch prediction works well, while random input "
        "is faster even though it causes branch mispredictions and pipeline flushes."
    )

    ok, _ = asyncio.run(board.verify_c12(answer, {}))

    assert ok is False


def test_board_wires_c7_and_c12_to_dedicated_verifiers():
    tasks = {task.n: task for task in board.build_tasks()}

    assert tasks["C7"].verifier is board.verify_c7
    assert tasks["C12"].verifier is board.verify_c12
    assert getattr(board.verify_c7, "is_contains_verifier", False) is True
    assert getattr(board.verify_c12, "is_contains_verifier", False) is True
