"""`_extract_json` must return the model's DECISION, not the first JSON-ish fragment.

It scanned for the FIRST balanced parseable object, which is wrong for the two shapes
real models actually produce, and both were verified against the live implementation:

  1. CHAIN OF THOUGHT. `_call_openai` falls back to `message["reasoning_content"]` when
     the visible content is empty (a reasoning model that truncated), so raw thinking is
     fed straight into this function. Thinking mentions options before choosing:
         "...I could click the category with {"tool": "click_travel"} but that might not
          sort by price... Final answer: {"tool": "extract_page_content"}"
     The first object is the option the model CONSIDERED AND REJECTED. Hydra was
     executing the tool the model decided against -- silent decision corruption on
     exactly the hard turns, and unique to the API pathway (the keyless claude-code
     route returns a clean JSON envelope).

  2. ECHOED SCHEMA. A model that restates the required format before answering yields
     the literal placeholder `{"tool": "<tool_name>", ...}` first. The docstring
     CLAIMED robustness to this ("an echoed (nested) schema before the real object") and
     measurably did not have it -- that one costs both pathways a wasted turn, because
     the placeholder tool does not exist and is refused downstream.

Rule: among all balanced parseable objects, prefer the LAST one that looks like a
DECISION (carries "tool" or "done", and is not a `<placeholder>`); otherwise fall back
to the FIRST parseable object exactly as before. That fallback is load-bearing --
`sdk.py` uses this same function for schema-driven data extraction, whose objects carry
neither key and must keep their existing behaviour.
"""
from __future__ import annotations

from hydra_aci.llm_policy import _extract_json

CHAIN_OF_THOUGHT = (
    "Let me think about this. The goal needs the cheapest book in Travel.\n"
    'I could click the category directly with {"tool": "click_travel", "args": {}} but\n'
    "that might not sort by price. The page is already loaded, so read it first.\n"
    'Final answer:\n{"tool": "extract_page_content", "args": {}}'
)

ECHOED_SCHEMA = (
    "Here is the required format:\n"
    '{"tool": "<tool_name>", "args": {"<param_key>": "<value>"}}\n'
    'And my choice:\n{"tool": "click_show_preview", "args": {}}'
)


def test_chain_of_thought_picks_the_final_decision_not_a_rejected_option():
    got = _extract_json(CHAIN_OF_THOUGHT)
    assert got == {"tool": "extract_page_content", "args": {}}, (
        f"picked {got} -- that is the option the model rejected, so Hydra would execute "
        "a tool the model decided against"
    )


def test_echoed_schema_picks_the_real_decision_not_the_placeholder():
    got = _extract_json(ECHOED_SCHEMA)
    assert got == {"tool": "click_show_preview", "args": {}}, (
        f"picked {got} -- a placeholder tool name is never a real decision"
    )


def test_done_signal_after_prose_is_found():
    text = 'I have the answer already, so I will stop.\n{"done": true, "answer": "42"}'
    assert _extract_json(text) == {"done": True, "answer": "42"}


def test_a_clean_single_object_is_unchanged():
    assert _extract_json('{"tool": "read_page", "args": {"query": "price"}}') == {
        "tool": "read_page",
        "args": {"query": "price"},
    }


def test_a_markdown_fenced_object_is_unchanged():
    assert _extract_json('```json\n{"tool": "read_page", "args": {}}\n```') == {
        "tool": "read_page",
        "args": {},
    }


def test_non_decision_json_still_returns_the_first_object():
    """The sdk.py schema-extraction contract: objects with neither `tool` nor `done`
    must behave exactly as before, or structured extraction changes meaning."""
    text = '{"title": "Widget", "price": "19.99"}\n{"trailing": "noise"}'
    assert _extract_json(text) == {"title": "Widget", "price": "19.99"}


def test_a_decision_is_preferred_over_later_non_decision_noise():
    """A trailing non-decision object must not displace a real decision."""
    text = '{"tool": "click_go", "args": {}}\nthen some telemetry: {"elapsed_ms": 12}'
    assert _extract_json(text) == {"tool": "click_go", "args": {}}
