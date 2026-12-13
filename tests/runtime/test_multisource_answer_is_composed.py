"""A goal whose answer is COMPOSED across sources must reach answer synthesis,
and synthesis must be able to say which source each value came from.

Two coupled defects in ``runtime/orchestrator.py``:

(a) The post-loop answer chain tried ``_derive_multisource_answer`` BEFORE
    ``_synthesize_answer_from_evidence``. The combiner returns non-empty whenever
    >=2 distinct sources were read, so for exactly the goals that need composing
    -- every goal whose value is assembled across pages -- synthesis was dead
    code. The run answered with a list of per-source excerpts
    ("From <url>: <page text>\\n\\nFrom <url>: <page text>") instead of an answer.

(b) ``_collect_synthesis_evidence`` returned bare ``list[str]`` and discarded
    ``entry["args"]["url"]``, so even when synthesis did run it was handed
    anonymous blobs and could not attribute a value to a source. The prompt then
    ended "Answer in one or two sentences, with no preamble", which actively
    suppresses a per-source breakdown.

This is not about any one site or goal. Any value composed across several reads
-- a spec compared between two vendors, a fact cross-referenced between a
primary source and an encyclopedia, a figure gathered from several shops -- hits
the same seam. Two unrelated scenario shapes are exercised below for that reason.

The source label is deliberately the URL's HOST, not the URL:
``_answer_grounded_in_evidence`` rebuilds the run's evidence WITHOUT labels, so
digits a label introduces (a port, an id in a path) can never be grounded and
would make a CORRECT answer that cited its source get discarded.
"""
from __future__ import annotations

import importlib

import pytest
from unittest.mock import AsyncMock

from hydra_aci.sdk import HydraSDK

orch_mod = importlib.import_module("hydra_aci.runtime.orchestrator")


# --------------------------------------------------------------------------
# Scenario 1: a spec compared across two unrelated vendor sites.
COMPARE_GOAL = (
    "Compare the advertised battery capacity listed on each product page and "
    "say which one is larger."
)
COMPARE_SOURCES = {
    "https://alpha-cells.test/model-x": (
        "Model X spec sheet. Battery capacity: 5200 mAh. Ships worldwide."
    ),
    "https://beta-power.test/model-y": (
        "Model Y spec sheet. Battery capacity: 4100 mAh. Ships worldwide."
    ),
}
COMPARE_ANSWER = "Model X is larger: alpha-cells.test lists 5200 mAh, beta-power.test 4100 mAh."

# --------------------------------------------------------------------------
# Scenario 2 (GENERALITY): a fact cross-referenced between a standards site and
# an encyclopedia. Nothing about it is a price, a product or a comparison of
# like items -- only the SHAPE (a value assembled from more than one source) is
# shared with scenario 1.
CROSSREF_GOAL = (
    "Cross-reference two sources: the ratification year the standards body "
    "publishes, and the number of participating member bodies the encyclopedia "
    "article states. Report both and cite where each came from."
)
CROSSREF_SOURCES = {
    "https://standards-body.test/reg/9001": (
        "Registry entry. Status: ratified. Ratification year: 2018. "
        "Supersedes the earlier draft."
    ),
    "https://reference-wiki.test/wiki/Standard_9001": (
        "The standard was developed with 34 participating member bodies "
        "and several observers."
    ),
}
CROSSREF_ANSWER = (
    "standards-body.test gives a ratification year of 2018; reference-wiki.test "
    "states 34 participating member bodies."
)


def _mounted(session_id: str) -> dict:
    return {
        "session_id": session_id,
        "browser_launched": False,
        "capabilities": [],
        "route_plan": {},
        "tools": [
            {
                "name": "read_web_page",
                "description": "read any URL",
                "parameters": {"type": "object", "properties": {}},
                "meta": {"action": "web_read"},
            }
        ],
    }


async def _read_each_then_bare_done(orch, session_id, goal, sources):
    """Read every source, then a bare ``done`` carrying no answer -- the shape a
    driver produces when it has gathered the facts but states none of them."""
    urls = list(sources)
    calls = {"n": 0}

    def policy(goal_, tools, history):
        calls["n"] += 1
        if calls["n"] <= len(urls):
            return ("read_web_page", {"url": urls[calls["n"] - 1]})
        return ("done", {})

    async def fake_call_tool(session_id_, tool_name, arguments):
        return {
            "tool": tool_name,
            "status": "completed",
            "success": True,
            "output": {"content": sources[(arguments or {}).get("url")]},
            "verification": {"status": "passed", "passed": True},
        }

    orch.call_tool = fake_call_tool
    return await orch._agent_loop(session_id, _mounted(session_id), goal, 8, policy)


def _answer_of(result) -> str:
    answer = result.get("answer")
    return answer.strip() if isinstance(answer, str) else ""


def _entry(url: str, content: str) -> dict:
    """A history entry in the shape the agent loop stamps for a read."""
    return {
        "tool": "read_web_page",
        "status": "completed",
        "success": True,
        "args": {"url": url},
        "output": {"content": content},
    }


class _Harness:
    """One orchestrator + a recording stand-in for the composing model."""

    def __init__(self, monkeypatch, reply):
        self.sdk = HydraSDK()
        self.orch = orch_mod.RuntimeOrchestrator(self.sdk)
        self.sdk.refresh_schemas = AsyncMock()
        self.prompts: list[str] = []

        async def fake_llm(prompt, *, vault=None):
            self.prompts.append(prompt)
            if isinstance(reply, Exception):
                raise reply
            return reply

        monkeypatch.setattr("hydra_aci.llm_policy.async_call_llm", fake_llm)

    async def aclose(self):
        for sid in tuple(self.sdk.kernel.sessions):
            await self.sdk.kernel.delete_session(sid)
        await self.sdk.stop()

    def synthesis_prompt(self) -> str:
        matching = [p for p in self.prompts if "Retrieved content:" in p]
        assert matching, (
            "answer synthesis was never reached: the post-loop chain answered "
            "from a rung above it. For a goal composed across sources the "
            "multi-source combiner is always non-empty, so ordering it first "
            "makes synthesis unreachable."
        )
        return matching[0]


# ==========================================================================
# (a) the ordering defect
# ==========================================================================

@pytest.mark.asyncio
async def test_a_compare_goal_reaches_answer_synthesis(monkeypatch):
    h = _Harness(monkeypatch, COMPARE_ANSWER)
    try:
        await _read_each_then_bare_done(
            h.orch, "s-cmp-reach", COMPARE_GOAL, COMPARE_SOURCES
        )
    finally:
        await h.aclose()
    h.synthesis_prompt()


@pytest.mark.asyncio
async def test_a_compare_goal_answers_instead_of_listing_excerpts(monkeypatch):
    """The user-visible symptom: the run returns per-source page excerpts."""
    h = _Harness(monkeypatch, COMPARE_ANSWER)
    try:
        result = await _read_each_then_bare_done(
            h.orch, "s-cmp-ans", COMPARE_GOAL, COMPARE_SOURCES
        )
    finally:
        await h.aclose()

    answer = _answer_of(result)
    assert answer == COMPARE_ANSWER, (
        f"the composed answer did not reach the result: {answer!r}"
    )
    assert "Ships worldwide" not in answer, (
        "the answer is a dump of per-source page excerpts, not an answer"
    )


@pytest.mark.asyncio
async def test_the_keyless_path_still_answers_from_every_source(monkeypatch):
    """Reordering must not cost the no-provider path its answer. With no model
    to compose with, the deterministic multi-source combiner still runs and its
    answer still carries EVERY fetched fact."""
    h = _Harness(monkeypatch, RuntimeError("no LLM provider configured"))
    try:
        result = await _read_each_then_bare_done(
            h.orch, "s-cmp-keyless", COMPARE_GOAL, COMPARE_SOURCES
        )
    finally:
        await h.aclose()

    answer = _answer_of(result)
    assert "5200" in answer and "4100" in answer, (
        f"the keyless multi-source fallback lost a fetched fact: {answer!r}"
    )


# ==========================================================================
# (b) the attribution defect
# ==========================================================================

@pytest.mark.asyncio
async def test_synthesis_evidence_names_each_source(monkeypatch):
    h = _Harness(monkeypatch, COMPARE_ANSWER)
    history = [_entry(url, text) for url, text in COMPARE_SOURCES.items()]
    try:
        answer = await h.orch._synthesize_answer_from_evidence(COMPARE_GOAL, history)
    finally:
        await h.aclose()

    prompt = h.synthesis_prompt()
    assert "alpha-cells.test" in prompt and "beta-power.test" in prompt, (
        "the composer was handed anonymous evidence blobs -- it cannot "
        f"attribute a value to a source:\n{prompt}"
    )
    # Each value must be attributable: its source is named on the same block.
    body = prompt.split("Retrieved content:\n", 1)[1]
    alpha_block, _, beta_block = body.partition("beta-power.test")
    assert "5200 mAh" in alpha_block, (
        "the label was not attached to the evidence it labels"
    )
    assert "4100 mAh" in beta_block
    assert answer == COMPARE_ANSWER


@pytest.mark.asyncio
async def test_the_prompt_does_not_suppress_a_per_source_breakdown(monkeypatch):
    """"Answer in one or two sentences, with no preamble" forbids exactly the
    shape a composed answer needs."""
    h = _Harness(monkeypatch, COMPARE_ANSWER)
    history = [_entry(url, text) for url, text in COMPARE_SOURCES.items()]
    try:
        await h.orch._synthesize_answer_from_evidence(COMPARE_GOAL, history)
    finally:
        await h.aclose()

    prompt = h.synthesis_prompt()
    assert "one or two sentences, with no preamble" not in prompt, (
        "the instruction that suppresses a per-source breakdown is still there"
    )
    assert "source" in prompt.split("Retrieved content:", 1)[0].lower(), (
        "nothing tells the composer it may attribute values to sources"
    )


def test_collect_synthesis_evidence_carries_the_source():
    pairs = orch_mod._collect_synthesis_evidence(
        [
            _entry("https://alpha-cells.test/model-x", "Battery capacity: 5200 mAh"),
            {
                "tool": "direct_fetch_data",
                "success": True,
                "output": {"data": "Battery capacity: 4100 mAh"},
            },
        ]
    )
    # The tool name is the LAST resort and still correct here: these entries were
    # built by hand and never passed through a sub-run, so nothing stamped them.
    # A real mounted read is attributed to its site by `_stamp_source_host` at the
    # sub-run boundary -- see
    # test_evidence_is_attributed_to_a_site_not_a_tool.py, which exists because
    # "from direct_fetch_data" reached a live answer whose goal asked which site
    # each value came from.
    assert [label for label, _ in pairs] == ["alpha-cells.test", "direct_fetch_data"], (
        f"the source of each piece of evidence was discarded: {pairs!r}"
    )
    assert len(pairs) == 2, f"two reads collapsed into one block: {pairs!r}"
    assert "5200" in pairs[0][1] and "4100" in pairs[1][1]


# ==========================================================================
# the trap: a label must never make a correct answer fail grounding
# ==========================================================================

def test_a_source_label_cannot_break_grounding():
    """`_answer_grounded_in_evidence` rebuilds the evidence WITHOUT labels and
    rejects any >=2-digit number absent from it. So the label must contribute no
    digits of its own: a host does, a URL with a port or an id in its path does
    not."""
    url = "https://shop.test:8443/p/998877/item"
    history = [_entry(url, "Battery capacity: 5200 mAh")]

    label = orch_mod._evidence_source_label(history[0])
    assert label == "shop.test"

    # A correct answer that cites its source survives ...
    assert orch_mod._answer_grounded_in_evidence(f"{label} lists 5200 mAh.", history) is True
    # ... whereas citing the full URL would have been thrown away, which is why
    # the label is the host.
    assert orch_mod._answer_grounded_in_evidence(f"{url} lists 5200 mAh.", history) is False


@pytest.mark.asyncio
async def test_the_label_keeps_no_port_or_path_digits(monkeypatch):
    h = _Harness(monkeypatch, "shop.test lists 5200 mAh.")
    history = [
        _entry("https://shop.test:8443/p/998877/item", "Battery capacity: 5200 mAh"),
        _entry("https://other.test/p/1234", "Battery capacity: 4100 mAh"),
    ]
    try:
        answer = await h.orch._synthesize_answer_from_evidence(COMPARE_GOAL, history)
    finally:
        await h.aclose()

    prompt = h.synthesis_prompt()
    labels_region = prompt.split("Retrieved content:\n", 1)[1]
    assert "8443" not in labels_region and "998877" not in labels_region
    assert "shop.test" in labels_region and "other.test" in labels_region
    assert answer == "shop.test lists 5200 mAh."


# ==========================================================================
# GENERALITY: a second, unrelated scenario shape
# ==========================================================================

@pytest.mark.asyncio
async def test_a_cross_referenced_fact_is_composed_and_attributed(monkeypatch):
    """Not a comparison, not a price, not two like items: one value from a
    standards registry and a different value from an encyclopedia article. Same
    seam, so the same fix must carry it."""
    h = _Harness(monkeypatch, CROSSREF_ANSWER)
    try:
        result = await _read_each_then_bare_done(
            h.orch, "s-xref", CROSSREF_GOAL, CROSSREF_SOURCES
        )
    finally:
        await h.aclose()

    prompt = h.synthesis_prompt()
    assert "standards-body.test" in prompt and "reference-wiki.test" in prompt
    answer = _answer_of(result)
    assert answer == CROSSREF_ANSWER, (
        f"a cross-referenced goal returned excerpts, not an answer: {answer!r}"
    )
    assert "2018" in answer and "34" in answer
    assert "Supersedes the earlier draft" not in answer
