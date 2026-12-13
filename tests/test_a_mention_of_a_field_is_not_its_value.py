"""A sentence that MENTIONS a field is not that field's value.

MEASURED LIVE on https://books.toscrape.com/ with a Pydantic model asking only
for `price`:

    price = "Warning! This is a demo website for web scraping purposes. Prices
             and ratings here were randomly assigned..."     (131 chars)

Verbatim, one line, and not a price. It won because `_field_label_pattern`
matched "**Price**s", nothing separator-shaped followed it, and
`_value_for_field` fell to its PROSE branch -- "there is no separator saying
where the value starts, so the sentence IS the value".

That rule is right and must stay: "Median household income was $74,580 in 2022"
carries its value inside the sentence and has no label separator either. The
difference is not the grammar, it is whether a VALUE IS ACTUALLY THERE.

MEASURED, and the separation is exact:

    line                                            field   implied type  has one?
    "Warning! ... Prices and ratings ..."           price   ['price']     False
    "Median household income was $74,580 in 2022"   income  ['price']     True

So the rule: in the PROSE branch, when the field name implies a value TYPE
(`text_scoring.goal_value_types`, the named owner), the line must contain a
value of that type (`VALUE_PATTERNS`, same owner). Otherwise the field is only
mentioned, and a mention is not an answer.

⚠ THE BOUNDS:
  * the LABELLED branch is untouched -- "Price: £51.77" still yields "£51.77",
    and a separator is direct evidence of where a value starts;
  * a field implying NO value type is untouched, because there is nothing to
    check it against and silence would be worse than prose;
  * prose that DOES carry the value keeps working -- this rejects mentions, not
    sentences.
"""

from __future__ import annotations

from hydra_aci.sdk import HydraSDK

BANNER = (
    "Warning! This is a demo website for web scraping purposes. "
    "Prices and ratings here were randomly assigned."
)
CENSUS = "Median household income was $74,580 in 2022"
LABELLED = "Product detail\nPrice: £51.77\nAvailability: In stock\n"


def test_a_sentence_that_only_mentions_the_field_is_not_its_value() -> None:
    """THE DEFECT: this 131-char banner arrived in a typed `price` field."""
    out = HydraSDK._fields_from_text(BANNER, ["price"])

    assert out["price"] is None, out["price"]


def test_the_unfilled_field_is_named() -> None:
    """Silence must be reported, or the caller cannot tell it from an answer."""
    out = HydraSDK._fields_from_text(BANNER, ["price"])

    assert "price" in out["extraction_incomplete"]


def test_prose_that_carries_the_value_still_resolves() -> None:
    """THE BOUND THAT MATTERS MOST. The prose branch exists for this line, which
    has no label separator either -- rejecting it would trade one silent
    wrongness for a silent blindness."""
    out = HydraSDK._fields_from_text(CENSUS, ["income"])

    assert out["income"] == CENSUS


def test_a_labelled_value_is_untouched() -> None:
    """The separator branch never reaches the new rule: a separator is direct
    evidence of where the value starts."""
    out = HydraSDK._fields_from_text(LABELLED, ["price"])

    assert out["price"] == "£51.77", out["price"]


def test_a_field_with_no_implied_value_type_is_untouched() -> None:
    """`author` implies no type in VALUE_PATTERNS, so there is nothing to verify
    against and today's behaviour stands."""
    prose = "The author is Jane Austen and the book is short."

    before_none = HydraSDK._fields_from_text(BANNER, ["author"])["author"]
    resolved = HydraSDK._fields_from_text(prose, ["author"])["author"]

    assert before_none is None
    assert resolved == prose


def test_a_date_field_rejects_a_sentence_with_no_date() -> None:
    """The rule generalises past money -- it is keyed on the field's own implied
    type, not on a list of price words.

    ⚠ Both sentences are phrased to MATCH the field's label, because whether a
    differently-worded sentence ("the book was published on ...") matches
    `publication_date` at all is a separate, pre-existing question about label
    patterns. This test isolates the rule being added."""
    mention = "Publication dates are assigned at random on this demo site."
    real = "Publication date was 12 March 2019 for this edition."

    assert HydraSDK._fields_from_text(mention, ["publication_date"])["publication_date"] is None
    assert HydraSDK._fields_from_text(real, ["publication_date"])["publication_date"] == real


def test_a_snake_case_field_still_implies_its_type() -> None:
    """⚠ THE RULE WOULD HAVE BEEN INERT WHERE IT IS MOST NEEDED.

    `goal_value_types` matches whole words and `_` is a word character, so
    `\\bdate\\b` never fires inside `publication_date`. MEASURED: publication_date
    -> [], unit_price -> [], item_count -> [] -- and Pydantic field names are
    snake_case BY CONVENTION, so untreated this rule would have skipped exactly
    the typed fields it exists to protect."""
    banner = "Unit prices on this page are randomised for the demo."

    assert HydraSDK._fields_from_text(banner, ["unit_price"])["unit_price"] is None
