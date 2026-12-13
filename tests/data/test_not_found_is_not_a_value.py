""""Not found" is the extractor saying it found nothing. It is not a value.

Z10 of Wave Zero. `JS_SEMANTIC_EXTRACT` writes a magic string when no element
matched (`action_executor.py:133`):

    if (!results[q]) results[q] = "Not found";

That dict is then returned verbatim. MEASURED:

    pydantic_model(**{"name": "Not found", "price": "Not found"})
        -> Product(name='Not found', price='Not found')     VALIDATES

So a field the page never contained comes back as a confidently-typed string
with a validation stamp on it. `sdk.py:3381` does `return pydantic_model(
**extracted_data)` and `sdk.py:4426` routes `extract()`'s **no-LLM-key
fallback** through `agentql_query` -- the zero-config path -- so this is the
default behaviour when no key is configured. `orchestrator.py:1114` records it
reaching a real answer already: `{"first release": "Not found"}`.

`verifier.py:435 _semantic_data_found` is the NAMED OWNER of "is this actually a
value": it already rejects `"not found"` case-insensitively. It was only ever
consulted by the verifier, never by the extraction path that produces the
string. This reuses that rule rather than inventing a second one.

THE VISION IS EXPLICIT: serve nothing rather than garbage. An absent key is
honest; a fabricated string that validates is the worst outcome available.

⚠ NOT touched here: the matcher's scoring (`bestMatchText` is loop-carried, so
the returned value may not belong to the winning element). That is plan item 53,
which is COUNCIL-GATED because two extractor rewrites already measured worse.
This unit changes only what happens to the sentinel the matcher itself emits.
"""

from __future__ import annotations

from hydra_aci.data.extract_validate import drop_not_found_sentinels


def test_the_sentinel_is_dropped() -> None:
    """THE DEFECT: this used to reach a Pydantic model and validate."""
    assert drop_not_found_sentinels({"name": "Not found"}) == {}


def test_case_and_whitespace_variants_are_dropped() -> None:
    """Reuses the owner's rule (`verifier._semantic_data_found`), which is
    case-insensitive and strips."""
    for variant in ("Not found", "not found", "NOT FOUND", "  Not Found  "):
        assert drop_not_found_sentinels({"x": variant}) == {}, variant


def test_a_real_value_survives() -> None:
    """THE BOUND. Dropping real data would be far worse than the defect."""
    payload = {"heading": "Example Domain", "price": "$10.01"}
    assert drop_not_found_sentinels(payload) == payload


def test_a_mixed_payload_keeps_only_what_was_found() -> None:
    out = drop_not_found_sentinels({"heading": "Example Domain", "stock_price": "Not found"})
    assert out == {"heading": "Example Domain"}


def test_a_value_that_merely_mentions_not_found_survives() -> None:
    """Only an EXACT sentinel is the extractor's own signal. A page whose text
    genuinely reads "no results were not found" is content, not a sentinel."""
    payload = {"msg": "Your search returned Not found results, try again"}
    assert drop_not_found_sentinels(payload) == payload


def test_non_string_values_are_untouched() -> None:
    payload = {"count": 0, "ok": False, "items": [], "nested": {"a": 1}}
    assert drop_not_found_sentinels(payload) == payload


def test_an_empty_string_is_also_not_a_value() -> None:
    """The matcher writes the sentinel only when falsy; an empty string that
    slipped through is the same claim."""
    assert drop_not_found_sentinels({"x": "", "y": "   "}) == {}


def test_a_non_dict_is_returned_unchanged() -> None:
    for value in (None, [], "text", 7):
        assert drop_not_found_sentinels(value) == value
