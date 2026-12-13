"""Both adapters receive byte-identical instruction text for the same task.

MEASURED at `e6eb7f8`, local-smoke, both adapters, pinned model. The harness's
own fairness audit reported::

    fair_contract_passed = False
    violations: [{'task_id': 'T4', 'distinct_prompt_hashes': 2,
                  'adapters_by_hash': {...: ['hydra'], ...: ['browser_use']},
                  'reason': 'prompt_mismatch'}]

and it was RIGHT. The two systems were given genuinely different tasks:

  browser_use  "Go to {b}/contact, fill the form with name 'Test', email
                't@t.co', message 'hi', then click the send/submit button."

  hydra        "Fill the contact form: name=Test, email=t@t.co, message=hi,
                then click send, THEN CALL extract_page_content ONCE to confirm
                the submission result before finishing."

Hydra's instruction names a Hydra-specific tool and prescribes an extra step;
browser-use gets no equivalent. Whether that made Hydra's task easier or harder
is beside the point -- it was not the same task, so no comparison drawn from it
means anything.

ROOT CAUSE: there was no single source for "the task". `TaskSpec` carried
`title` and `description` (both human-facing) but no agent-facing instruction,
so each adapter invented its own text -- browser-use in a hardcoded
`_task_prompt` dict, Hydra inline at its `sdk.run(goal=...)` call.

THE FIX IS ONE OWNER: `TaskSpec.instruction`, formatted with the run's base URL,
which BOTH adapters use and record. Byte-identity then holds by construction
rather than by two authors happening to agree.

⚠ THIS MAY COST HYDRA T4. Removing the `extract_page_content` hint removes
guidance Hydra alone was getting. If Hydra then fails T4, that is a real
capability finding and must be reported as one -- keeping an unequal instruction
to protect a passing number is exactly the dishonesty this audit exists to catch.
"""

from __future__ import annotations

from benchmarks.harness.tasks import LOCAL_13_TASK_SUITE, TaskSpec


BASE = "http://127.0.0.1:8099"


def _spec(task_id: str) -> TaskSpec:
    for spec in LOCAL_13_TASK_SUITE:
        if spec.task_id == task_id:
            return spec
    raise AssertionError(f"{task_id} not in the local suite")


class TestTheSpecOwnsTheInstruction:
    def test_taskspec_has_an_instruction_field(self) -> None:
        assert hasattr(TaskSpec("X", "t", "d"), "instruction")

    def test_t4_carries_one(self) -> None:
        assert _spec("T4").instruction.strip(), (
            "T4 is the LLM-driven task the fairness audit flagged; it must own "
            "its instruction instead of each adapter inventing one"
        )

    def test_the_instruction_takes_the_base_url(self) -> None:
        # The reference app's port is chosen at runtime, so the shared text must
        # be a template rather than a baked-in URL.
        assert "{base}" in _spec("T4").instruction

    def test_it_states_the_form_values(self) -> None:
        rendered = _spec("T4").instruction.format(base=BASE)
        for token in ("Test", "t@t.co", "hi"):
            assert token in rendered

    def test_it_does_not_name_a_hydra_specific_tool(self) -> None:
        # The whole defect: one side was told which tool to call.
        rendered = _spec("T4").instruction.format(base=BASE).lower()
        for leaked in ("extract_page_content", "input_", "query_semantic_data"):
            assert leaked not in rendered, (
                f"the shared instruction names {leaked!r}, which only one system has"
            )


class TestTheTwoFactsStaySeparate:
    """`last_dispatched_prompts` means what was SENT; `last_instruction` means
    what the system was GIVEN. Overloading one for both made the fair-contract
    check unsatisfiable, because browser-use's adapter never sees its Agent's
    internal prompts while Hydra's records its own composed planner text."""

    def test_the_evidence_prefers_the_instruction(self) -> None:
        from benchmarks.harness.runner import _adapter_attempt_evidence, compute_prompt_hash

        class _A:
            last_dispatched_prompts = ["internal planner text with tools+history"]
            last_instruction = "Go to X and do Y."
            last_model_used = "m"
            last_attempt_llm_driven = True

        ev = _adapter_attempt_evidence(_A())
        assert ev["prompt_hash"] == compute_prompt_hash("Go to X and do Y.")

    def test_it_falls_back_to_dispatched_prompts(self) -> None:
        # Adapters that report no instruction keep their previous behaviour.
        from benchmarks.harness.runner import _adapter_attempt_evidence, compute_prompt_hash

        class _B:
            last_dispatched_prompts = ["only prompt"]
            last_instruction = None
            last_model_used = "m"
            last_attempt_llm_driven = True

        ev = _adapter_attempt_evidence(_B())
        assert ev["prompt_hash"] == compute_prompt_hash("only prompt")

    def test_two_adapters_with_the_same_instruction_agree(self) -> None:
        from benchmarks.harness.runner import _adapter_attempt_evidence

        class _H:
            last_dispatched_prompts = ["hydra internal"]
            last_instruction = "SAME TASK"
            last_model_used = "m"
            last_attempt_llm_driven = True

        class _B:
            last_dispatched_prompts = ["SAME TASK"]
            last_instruction = "SAME TASK"
            last_model_used = "m"
            last_attempt_llm_driven = True

        assert (
            _adapter_attempt_evidence(_H())["prompt_hash"]
            == _adapter_attempt_evidence(_B())["prompt_hash"]
        )


class TestBothAdaptersUseIt:
    def test_browser_use_prefers_the_shared_instruction(self) -> None:
        import inspect

        from benchmarks.harness import adapters

        src = inspect.getsource(adapters.BrowserUseAdapter)
        assert "instruction" in src, (
            "browser-use still builds its own task text and cannot match Hydra"
        )

    def test_hydra_prefers_the_shared_instruction(self) -> None:
        import inspect

        from benchmarks.harness import adapters

        src = inspect.getsource(adapters.HydraAdapter)
        assert "instruction" in src, (
            "Hydra still hardcodes its T4 goal and cannot match browser-use"
        )

    def test_hydra_still_records_what_it_dispatched(self) -> None:
        # The truthfulness contract must survive this change.
        import inspect

        from benchmarks.harness import adapters

        src = inspect.getsource(adapters.HydraAdapter)
        assert "last_dispatched_prompts.append(prompt)" in src
