"""A typed field gets ONE value the page states, or an honest refusal.

THE 100 item 53, the half the council ruled and the last commit did not finish.
`query_semantic_data`'s driver-facing path now quotes the page; TWO PUBLIC SDK
paths still ran the deleted-in-spirit matcher:

    export_to_pydantic  sdk.py:3449
    agentql_query       sdk.py:3465   <- extract()'s NO-LLM-KEY fallback,
                                         i.e. the zero-config default path

⚠ AND THE SAME FUNCTION ALREADY KNEW BETTER, TWENTY LINES UP. The DOCUMENT rung
of `export_to_pydantic` resolves fields with `_fields_from_text` and, when the
text does not state them, raises

    ValueError: ... does not state required field(s) [...]; refusing to fabricate them

while the BROWSER rung fed `JS_SEMANTIC_EXTRACT`'s output straight into
`pydantic_model(**...)`. One function, two rungs, opposite honesty.

MEASURED LIVE on https://books.toscrape.com/ with a Book(title, price,
warehouse_phone_number) model, before this change:

    title = ''
    price = "A Light in the ...\\n\\n?51.77\\n\\n In stock\\n\\nAdd to basket\\n\\n
             Tipping the Velvet\\n\\n?53.74\\n\\n In stock\\n\\nAdd to basket..."

Hundreds of characters of the whole listing, in a `price: str` field, VALIDATED.
The matcher's `nextElementSibling` rule stole the `<li>` containing the rest of
the page. A caller reading `book.price` gets that, with a schema stamp on it --
silent wrongness, which the vision calls the worst outcome available.

`agentql_query` on the same page returned `{}` for all three queries.

THE RULING APPLIED: `_fields_from_text` is already declared "the single owner of
that rule for every no-LLM extraction path" and its contract is exactly what a
typed model needs -- ONE value per field or None, scoped to a single line, cut
before any other field's label, with the unfilled fields NAMED. The browser rung
reuses it, and reuses the refusal the document rung already raises.

⚠ THE BOUNDS:
  * a field's value must be VERBATIM on the page and at most one line -- a blob
    is a fabrication however true its substrings are;
  * a field the page does not state is never invented: it is named in the
    refusal, exactly as the document rung already does;
  * `agentql_query` keeps returning a dict of strings (it is public API), but
    quotes rather than answers, and omits what the page does not state.
"""

from __future__ import annotations

import pytest

from hydra_aci.sdk import HydraSDK

# A bare listing with no field LABELS -- the shape of books.toscrape.com.
PAGE = (
    "Books to Scrape\n"
    "A Light in the Attic\n"
    "£51.77\n"
    "In stock\n"
    "Tipping the Velvet\n"
    "£53.74\n"
)
# A labelled page, which is what `_fields_from_text` can actually resolve.
LABELLED = (
    "Product detail\n"
    "Title: A Light in the Attic\n"
    "Price: £51.77\n"
    "Availability: In stock\n"
)


def test_a_field_the_text_states_is_one_line_not_a_blob() -> None:
    """THE DEFECT: `price` came back as the whole listing, hundreds of chars.

    Measured against the owner's real contract: it resolves a field from a
    LABELLED line. That is the difference between a value and an excerpt."""
    out = HydraSDK._fields_from_text(LABELLED, ["price"])

    value = out["price"]
    assert value, out
    assert "\n" not in str(value), value
    assert len(str(value)) < 40, value


def test_every_field_value_is_verbatim_on_the_page() -> None:
    """The contract that makes a wrong answer impossible rather than unlikely."""
    out = HydraSDK._fields_from_text(LABELLED, ["price", "title"])

    assigned = [v for k, v in out.items() if k != "extraction_incomplete" and v]
    assert assigned, out
    for field, value in out.items():
        if field == "extraction_incomplete" or value is None:
            continue
        assert str(value) in LABELLED, (field, value)


def test_an_unlabelled_listing_refuses_instead_of_returning_an_excerpt() -> None:
    """⚠ THE TRADE, STATED. A bare listing (books.toscrape.com) carries no field
    labels, so the honest owner resolves NOTHING and the call refuses. Before,
    it returned the whole listing inside `price`. Refusing where it used to
    answer is the POINT -- serve nothing rather than garbage."""
    out = HydraSDK._fields_from_text(PAGE, ["price", "title"])

    assert out["price"] is None and out["title"] is None
    assert set(out["extraction_incomplete"]) == {"price", "title"}


def test_a_field_the_page_does_not_state_is_named_not_invented() -> None:
    """Silence is reported, never filled in."""
    out = HydraSDK._fields_from_text(PAGE, ["warehouse_phone_number"])

    assert out["warehouse_phone_number"] is None
    assert "warehouse_phone_number" in out["extraction_incomplete"]


@pytest.mark.asyncio
async def test_the_browser_rung_refuses_rather_than_fabricating(monkeypatch) -> None:
    """THE ASYMMETRY, closed. The document rung raised "refusing to fabricate
    them"; the browser rung built a model out of whatever the matcher returned.
    Both rungs must now answer the same way."""
    from pydantic import BaseModel

    class Book(BaseModel):
        warehouse_phone_number: str

    sdk = object.__new__(HydraSDK)

    with pytest.raises(ValueError) as raised:
        HydraSDK._typed_fields_or_refuse(
            sdk, PAGE, Book, ["warehouse_phone_number"], "https://books.toscrape.com/"
        )

    assert "refusing to fabricate" in str(raised.value)
    assert "warehouse_phone_number" in str(raised.value)


def test_a_model_the_page_does_support_is_built() -> None:
    """The common path must not move: fields the page states still come back."""
    from pydantic import BaseModel

    class Priced(BaseModel):
        price: str

    sdk = object.__new__(HydraSDK)
    model = HydraSDK._typed_fields_or_refuse(
        sdk, LABELLED, Priced, ["price"], "https://books.toscrape.com/"
    )

    assert model.price in LABELLED
    assert "\n" not in model.price


def test_the_old_matcher_is_gone() -> None:
    """The council ruled it deleted. While it exists, some path can still reach
    it -- and two public ones did for a whole iteration after the ruling."""
    import hydra_aci.action_executor as ae

    assert not hasattr(ae, "JS_SEMANTIC_EXTRACT")
