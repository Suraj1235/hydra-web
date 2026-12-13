"""`extract_text` must hold what the run RETRIEVED, not the tool's envelope.

COUNCIL RULING B1 (run wf_26c99223-d10). `extract_text` renders each trace
step's result with `str(out)`, so a dict result arrives as its Python repr::

    "{'success': True, 'details': 'Static app data query completed -- 12
      same-site link(s) available...', 'query': '1. first ranked story title',
      'matches': [{'path': 'line:2', 'key': '', 'value': '1. |  [ upvote'}, ...]}"

MEASURED at 65fda19 on a real C2 run: three such lines, 10393 / 4151 / 10393
chars, and the page itself only reachable inside `matches[].value`. Every
verifier that greps the capture is therefore grepping a repr -- the retrieved
bytes are in there, wrapped in punctuation, alongside `details` prose the tool
composed about itself.

That prose is not neutral filler. `details` is written by Hydra
(`action_executor.py`, "Static app data query completed -- N same-site link(s)
available if the answer is not here; read the best match with read_web_page")
and `query` is the model's own words echoed back. Both are MODEL-SIDE text
sitting inside a stream whose entire purpose is to be model-INDEPENDENT: it
exists so a synthesized answer cannot validate itself (the C4 finding, which is
why `run_result['answer']` is excluded).

THE SEAM IS AN EXISTING OWNER, NOT A NEW UNWRAPPER. Four attempts wrote
bespoke parsers for this and all four were reverted.
`hydra_aci/runtime/orchestrator.py:2081` `_evidence_payload_text` already does
it, has 8 production call sites, and already reads
``content/text/markdown -> body/json/mcp_response/response ->
extracted_data/data/matches/value`` while never touching `details`, `query` or
`success`. Verified by grep before this test was written.

Direction of dependency is safe: `benchmarks/` already imports `hydra_aci`, and
`extract_text` has ZERO callers inside `hydra_aci/`.
"""

from __future__ import annotations

from benchmarks.realsite_board import extract_text


def _run(result: object) -> dict:
    return {"trace": [{"result": result}]}


class TestTheEnvelopeIsUnwrapped:
    def test_static_data_query_matches_reach_the_capture(self) -> None:
        text = extract_text(
            _run(
                {
                    "success": True,
                    "details": "Static app data query completed -- 12 same-site link(s)",
                    "query": "1. first ranked story title link points",
                    "matches": [
                        {"path": "line:4", "key": "", "value": "1. |  [ upvote"},
                        {"path": "line:6", "key": "", "value": "Gemini 3.7 Flash"},
                    ],
                }
            )
        )
        assert "Gemini 3.7 Flash" in text, "the retrieved page never reached the capture"

    def test_the_tools_own_prose_is_excluded(self) -> None:
        text = extract_text(
            _run(
                {
                    "success": True,
                    "details": "Static app data query completed -- 12 same-site link(s)",
                    "query": "the top story right now",
                    "matches": [{"path": "line:6", "value": "Gemini 3.7 Flash"}],
                }
            )
        )
        assert "same-site link" not in text, "Hydra's own prose is grounding the answer"
        assert "the top story right now" not in text, "the model's query is grounding itself"

    def test_extract_content_style_content_still_arrives(self) -> None:
        text = extract_text(_run({"success": True, "content": "The page body is here."}))
        assert "The page body is here." in text

    def test_an_api_response_body_still_arrives(self) -> None:
        text = extract_text(_run({"success": True, "body": '{"default_branch": "master"}'}))
        assert "master" in text


class TestNothingRetrievedIsLost:
    """Over-reach controls. Unwrapping must not DROP content it used to carry."""

    def test_a_plain_string_result_is_unchanged(self) -> None:
        text = extract_text(_run("Plain retrieved page text"))
        assert "Plain retrieved page text" in text

    def test_a_payloadless_envelope_contributes_nothing_rather_than_its_repr(self) -> None:
        # A click/navigate envelope carries no retrieved bytes. It must not
        # contribute `{'success': True, 'details': 'Clicked'}` to a stream that
        # verifiers grep for answers.
        text = extract_text(_run({"success": True, "details": "Clicked 'Search'"}))
        assert "Clicked" not in text

    def test_the_data_blob_is_still_captured(self) -> None:
        # run_result['data'] is a separate source from the trace and must survive.
        text = extract_text({"data": "structured payload here", "trace": []})
        assert "structured payload here" in text

    def test_multiple_steps_are_all_captured(self) -> None:
        text = extract_text(
            {
                "trace": [
                    {"result": {"success": True, "content": "first page"}},
                    {"result": {"success": True, "content": "second page"}},
                ]
            }
        )
        assert "first page" in text and "second page" in text
