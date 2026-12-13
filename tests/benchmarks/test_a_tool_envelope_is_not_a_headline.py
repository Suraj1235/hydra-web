"""C2's churn-proof fallback must compare headlines, not tool envelopes.

MEASURED live at a5dae2b, C2 failing 2/2::

    no match in live top-5 ['Gemini 3.7 Flash', 'Accelerating GPT-5.6 Sol Ultrafast',
      'NP-Overrated', 'Understanding is the new bottlenec', 'Donkey.bas is 45 Years Old']
    nor in the top-2 captured headlines
      ["{'success': True, 'details': 'Stat", "{'success': True, 'details': 'Stat"]

Hydra answered "Mistral OCR 4.1", which IS on the live front page -- verified
directly, at rank 6 -- so it read a real current story that had fallen out of the
top 5 by the time the verifier fetched ground truth, minutes later. That is
exactly the race `verify_c2`'s churn-proof pass exists to absorb: judge against
the page the RUN saw.

But the fallback never saw a headline. `_c2_captured_top_headlines` takes
`extract_text(run_result)` and returns its first two lines over 12 chars, and
`extract_text` flattens tool RESULTS into that stream -- so the "top-2 captured
headlines" were two serialized `{'success': True, ...}` envelopes and matched
nothing. The mitigation was inert, and the class failed on rotation rather than
on capability, which is the precise failure its docstring says it was built to
prevent.

This is instrument code, and the fix belongs here: `extract_text` is defined in
this file and has zero callers in `hydra_aci/`, so nothing about Hydra's own
answer path changes.
"""

from __future__ import annotations

from benchmarks.realsite_board import _c2_captured_top_headlines


def _run(text: str) -> dict:
    # extract_text deliberately EXCLUDES run_result["answer"] (a synthesized
    # answer must not re-validate itself), so the capture goes in a trace step's
    # result -- the same place the measured envelopes came from.
    return {"trace": [{"result": text}]}


class TestEnvelopesAreNotHeadlines:
    def test_the_measured_envelope_is_skipped(self) -> None:
        out = _c2_captured_top_headlines(
            _run(
                "{'success': True, 'details': 'Started browser session'}\n"
                "{'success': True, 'details': 'Statistics collected'}\n"
                "Mistral OCR 4.1\n"
                "Gemini 3.7 Flash\n"
            )
        )
        assert out, "every line was discarded"
        assert not any("success" in line and line.lstrip().startswith("{") for line in out), (
            f"a tool envelope was returned as a headline: {out}"
        )
        assert "Mistral OCR 4.1" in out[0]

    def test_json_framed_envelopes_are_skipped_too(self) -> None:
        out = _c2_captured_top_headlines(
            _run('{"success": true, "details": "navigated"}\nNP-Overrated is a good read\n')
        )
        assert out and "NP-Overrated" in out[0]

    def test_headlines_keep_their_rank_order(self) -> None:
        out = _c2_captured_top_headlines(
            _run("{'success': True, 'details': 'x'}\nFirst Story Headline\nSecond Story Headline\n")
        )
        assert out[0].startswith("First Story")


class TestRealHeadlinesSurvive:
    """Over-reach controls: the filter must not eat legitimate headlines."""

    def test_a_headline_mentioning_success_survives(self) -> None:
        out = _c2_captured_top_headlines(
            _run("The success of Rust in the Linux kernel\nAnother headline here\n")
        )
        assert "success of Rust" in out[0]

    def test_a_headline_with_braces_survives(self) -> None:
        # A real HN title can contain braces without being an envelope.
        out = _c2_captured_top_headlines(_run("Show HN: {fmt} 11 is released today\nSecond one\n"))
        assert "{fmt}" in out[0]

    def test_an_all_envelope_capture_yields_nothing_rather_than_junk(self) -> None:
        # Better to return no candidate than to compare against an envelope: a
        # false NEGATIVE costs one class, a false positive grades nothing.
        out = _c2_captured_top_headlines(
            _run("{'success': True, 'details': 'a'}\n{'success': True, 'details': 'b'}\n")
        )
        assert out == []

    def test_an_empty_run_is_empty(self) -> None:
        assert _c2_captured_top_headlines(_run("")) == []
