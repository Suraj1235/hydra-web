"""browser_use must attempt the tasks its own spec declares it applicable to.

T11 (scrape_markdown), T12 (structured_extract) and T13 (crawl_pages) all list
``browser_use`` in ``TaskSpec.applicability`` -- the task author declared the
adapter should be able to attempt them -- and ``PlaywrightAdapter``, a
same-category peer, actually completes all three. browser_use nonetheless
returned ``n_a`` for them with "no browser_use task definition wired in this
harness".

That is precisely the shape ``audit_convenient_n_a`` calls dodging the
comparison rather than reporting a genuine incapability, with
``declared_applicable`` named as "the strongest evidence of convenience". It
also shrinks O3's comparable set from 7 tasks to 4.

The gap was wiring, not capability: the installed browser_use exposes
``output_model_schema``/``extraction_schema``, so a structured answer is well
within what the agent can produce. Here the required JSON shape is carried in
the SHARED instruction instead, so both systems still receive byte-identical
prompt bytes and browser_use gets no structured-output crutch that Hydra's
prompt does not also name.

The hardening of the T11/T12 scorers must survive: they were deliberately
written so "a raw markdown dump no longer passes". Wiring a text-returning
agent into them is exactly the change that could quietly undo that, so it is
asserted here directly.
"""

from __future__ import annotations

import json

import pytest

from benchmarks.harness import adapters as A
from benchmarks.harness.tasks import (
    CRAWL_PAGE_COUNT,
    LOCAL_13_TASK_SUITE,
    PRODUCT_NAMES,
    PRODUCT_PRICES,
)

DECLARED = ("T11", "T12", "T13")


def _spec(task_id: str):
    for spec in LOCAL_13_TASK_SUITE:
        if spec.task_id == task_id:
            return spec
    raise AssertionError(f"{task_id} missing from LOCAL_13_TASK_SUITE")


@pytest.mark.parametrize("task_id", DECLARED)
def test_the_spec_declares_browser_use_applicable(task_id: str) -> None:
    """The premise. If this fails the rest of the file is moot."""
    assert "browser_use" in _spec(task_id).applicability


@pytest.mark.parametrize("task_id", DECLARED)
def test_browser_use_does_not_take_the_n_a_escape_hatch(task_id: str) -> None:
    """A task the spec declares applicable must be wired, not marked n_a."""
    assert task_id in A._BROWSER_USE_WIRED_TASKS


@pytest.mark.parametrize("task_id", DECLARED)
def test_the_shared_instruction_names_the_json_shape(task_id: str) -> None:
    """Both adapters get the same bytes, and those bytes ask for JSON.

    Without a stated shape the agent returns prose, the hardened scorer
    correctly rejects it, and the task fails for a reason that is the
    harness's fault rather than the agent's.
    """
    instruction = (getattr(_spec(task_id), "instruction", "") or "").strip()
    assert instruction, f"{task_id} carries no shared instruction"
    assert "json" in instruction.lower()
    assert "{base}" in instruction


def test_a_conforming_scrape_object_passes_t11() -> None:
    payload = {
        "markdown": "# Catalogue\n" + "\n".join(f"- {n}" for n in PRODUCT_NAMES),
        "links": ["/products", "/about"],
        "metadata": {"title": "Reference Shop"},
    }
    assert A._score_structured_result("T11", json.dumps(payload)) is True


def test_a_conforming_extract_object_passes_t12() -> None:
    payload = {
        "products": [{"name": n, "price": p} for n, p in PRODUCT_PRICES.items()],
    }
    assert A._score_structured_result("T12", json.dumps(payload)) is True


def test_a_conforming_crawl_object_passes_t13() -> None:
    payload = {"pages": [f"/page-{i}" for i in range(CRAWL_PAGE_COUNT)]}
    assert A._score_structured_result("T13", json.dumps(payload)) is True


def test_fenced_json_is_accepted() -> None:
    """Agents routinely wrap their answer in a markdown fence."""
    payload = {"products": [{"name": n, "price": p} for n, p in PRODUCT_PRICES.items()]}
    fenced = f"Here is the data:\n```json\n{json.dumps(payload)}\n```\nDone."
    assert A._score_structured_result("T12", fenced) is True


@pytest.mark.parametrize("task_id", ("T11", "T12"))
def test_a_raw_dump_carrying_every_ground_truth_string_still_fails(task_id: str) -> None:
    """THE HARDENING. The scorers were written so a blob that merely CONTAINS
    the right substrings cannot pass. Wiring a text-returning agent must not
    reopen that hole."""
    dump = "PRODUCTS: " + ", ".join(
        f"{name} costs ${price}" for name, price in PRODUCT_PRICES.items()
    )
    assert A._score_structured_result(task_id, dump) is False


def test_prose_without_json_fails_rather_than_raising() -> None:
    assert A._score_structured_result("T12", "I could not find the products.") is False


def test_an_unwired_task_id_is_not_silently_passed() -> None:
    assert A._score_structured_result("T99", '{"products": []}') is False
