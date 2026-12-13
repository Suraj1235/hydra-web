"""The synthesizer's payloads carry retrieved content, not tool envelopes.

B1 (`ba607c6`) routed `extract_text` through `_evidence_payload_text` so Hydra's
own prose could not ground an answer. It MISSED THE SIBLING:
`extract_source_payloads` still did `str(out)[:40000]`, and that is the function
`build_findings_window` consumes -- so the path VERIFIERS read was cleaned while
the path the SYNTHESIZER reads kept carrying envelopes.

MEASURED live on C20 (`quotes.toscrape.com/js`, "How many quotes are shown on
this page, and name one author?"). Two runs of the identical goal:

    run A   window 1845 chars, contains "Einstein" and "Rowling"
    run B   window head = {'success': False, 'error': "Browser action
            'semantic_extract' requires an active page"}

In run B the synthesizer was handed an ERROR ENVELOPE as its findings, correctly
reported the answer absent (it was told to say NO ANSWER FOUND rather than
invent), and the class scored `raw_evidence` -> fail. That is the intermittent
C19/C20/C21 failure, on code that passed hours earlier.

Two distinct defects sit behind that, and only the second is fixed here:

  1. `semantic_extract` intermittently fires without an active page -- a browser
     sequencing defect in hydra_aci, recorded but NOT addressed here.
  2. an error envelope reaches the synthesizer's window at all -- THIS. Even when
     (1) happens, "the tool failed" is not retrieved content and must not be
     offered as findings.

Fixing (2) does not make the run succeed; it makes the failure honest, and stops
Hydra's own error text being treated as evidence about the page.
"""

from __future__ import annotations

from benchmarks.realsite_board import build_findings_window, extract_source_payloads


def _run(*results: object) -> dict:
    return {"trace": [{"result": r} for r in results]}


class TestEnvelopesDoNotReachTheSynthesizer:
    def test_the_measured_error_envelope_is_excluded(self) -> None:
        run = _run(
            {
                "success": False,
                "error": "Browser action 'semantic_extract' requires an active page",
            }
        )
        payloads = extract_source_payloads(run)
        blob = " ".join(payloads)
        assert "requires an active page" not in blob, (
            "Hydra's own error prose is being offered to the synthesizer as findings"
        )

    def test_a_payloadless_envelope_contributes_nothing(self) -> None:
        assert extract_source_payloads(_run({"success": True, "details": "Clicked"})) == []

    def test_the_window_built_from_it_is_empty(self) -> None:
        run = _run({"success": False, "error": "Browser action requires an active page"})
        assert build_findings_window(extract_source_payloads(run), budget=12000, question="q") == ""


class TestRealContentStillArrives:
    def test_extract_content_style_content_survives(self) -> None:
        run = _run({"success": True, "content": "Albert Einstein said something quotable."})
        assert "Albert Einstein" in " ".join(extract_source_payloads(run))

    def test_a_plain_string_result_survives(self) -> None:
        assert "page text here" in " ".join(extract_source_payloads(_run("page text here")))

    def test_multiple_sources_are_kept_separate(self) -> None:
        run = _run({"success": True, "content": "aaa"}, {"success": True, "content": "bbb"})
        payloads = extract_source_payloads(run)
        assert len(payloads) == 2, payloads

    def test_a_mixed_run_keeps_only_the_content(self) -> None:
        # The realistic shape: one failed tool, one that retrieved something.
        run = _run(
            {"success": False, "error": "requires an active page"},
            {"success": True, "content": "Rowling wrote it"},
        )
        blob = " ".join(extract_source_payloads(run))
        assert "Rowling" in blob and "active page" not in blob
