"""The line that CARRIES the value must beat the line that merely mentions it.

⚠ THIS IS A DEFECT THE PREVIOUS COMMIT INTRODUCED, found by measuring its own
fix on a second page.

`1e06de9` stopped a sentence that merely mentions a field from becoming its
value ("Warning! ... Prices and ratings here were randomly assigned." in a typed
`price`). It did so by VETOING the winning line after selection. But selection
is by reading order among equal scores, so on a real product page the banner
wins, the veto fires, and the function returns None -- while the line that
actually holds the price sits six lines below and was already a candidate.

MEASURED on the REAL page
https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html,
the ranked candidates for "price":

    line:5   has_price=True    "£51.77"
    line:6   has_price=False   "In stock (22 available)"
    line:7   has_price=False   "Warning! This is a demo website ... Prices ..."
    line:13  has_price=True    "Price (excl. tax)£51.77"      <- the answer
    line:14  has_price=True    "Price (incl. tax)£51.77"
    line:15  has_price=True    "Tax£0.00"

Line 13 is the ordinary shape of a spec table: `innerText` joins the `<th>` and
`<td>` with no separator, so "Price (excl. tax)" and "£51.77" arrive
concatenated. Before the veto the banner was returned; after it, None. The
correct value was reachable the whole time.

So the type check belongs in the CANDIDATE FILTER, not in the verdict: a line
that lacks the value type the field implies is not a candidate at all, and the
next one that has it wins on its own merits.

⚠ THE BOUND THAT MADE THIS SUBTLE. Rule 3 -- a label alone on its line with the
value on the NEXT line ("Price:\\n£51.77", the ordinary form layout) -- is a line
that legitimately carries no value. Filtering it out would break it. So a
bare-label-awaiting-its-value is kept; a sentence that mentions the field and
carries nothing is not.

⚠ AND AMBIGUITY IS STILL A REFUSAL. The listing page has TWENTY distinct bare
price lines and no labelled row. Nothing there identifies "the" price, so it
still resolves to None. Answering it would rebuild the guessing this whole chain
removed.
"""

from __future__ import annotations

from hydra_aci.sdk import HydraSDK

# The real detail page's shape: a banner that mentions prices, ABOVE the row
# that holds one.
DETAIL = (
    "A Light in the Attic\n"
    "£51.77\n"
    "In stock (22 available)\n"
    "Warning! This is a demo website for web scraping purposes. Prices and "
    "ratings here were randomly assigned.\n"
    "Product Information\n"
    "UPCa897fe39b1053632\n"
    "Price (excl. tax)£51.77\n"
    "Tax£0.00\n"
)

# The real listing page's shape: many bare prices, no labelled row.
LISTING = (
    "Books to Scrape\n"
    "Warning! This is a demo website for web scraping purposes. Prices and "
    "ratings here were randomly assigned.\n"
    "A Light in the Attic\n£51.77\n"
    "Tipping the Velvet\n£53.74\n"
    "Soumission\n£50.10\n"
)

BANNER_ONLY = (
    "Warning! This is a demo website for web scraping purposes. "
    "Prices and ratings here were randomly assigned."
)
CENSUS = "Median household income was $74,580 in 2022"
LABELLED = "Product detail\nPrice: £51.77\nAvailability: In stock\n"
NEXT_LINE = "Product detail\nPrice:\n£51.77\nAvailability: In stock\n"


def test_the_row_that_holds_the_price_wins_over_the_banner() -> None:
    """THE DEFECT: the banner outranked it, the veto killed the banner, and the
    answer that was sitting right there never got its turn."""
    value = HydraSDK._fields_from_text(DETAIL, ["price"])["price"]

    assert value is not None, "the page states a price and it was refused"
    assert "51.77" in value, value


def test_the_returned_line_is_verbatim_from_the_page() -> None:
    """Whatever wins must still be the page's own text."""
    value = HydraSDK._fields_from_text(DETAIL, ["price"])["price"]

    assert value in DETAIL, value


def test_an_ambiguous_listing_is_still_refused() -> None:
    """THE BOUND. Twenty distinct bare prices and no labelled row: nothing there
    says which is 'the' price, so answering would be a guess."""
    out = HydraSDK._fields_from_text(LISTING, ["price"])

    assert out["price"] is None, out["price"]
    assert "price" in out["extraction_incomplete"]


def test_a_label_whose_value_is_on_the_next_line_still_resolves() -> None:
    """THE BOUND THAT MADE THIS SUBTLE. A bare label legitimately carries no
    value on its own line; filtering it out as 'a mention' would break the
    ordinary form layout that rule 3 exists for."""
    value = HydraSDK._fields_from_text(NEXT_LINE, ["price"])["price"]

    assert value == "£51.77", value


def test_a_mention_alone_is_still_not_a_value() -> None:
    """The previous commit's property must survive: with nothing else on the
    page, a sentence that mentions prices resolves to nothing."""
    assert HydraSDK._fields_from_text(BANNER_ONLY, ["price"])["price"] is None


def test_prose_that_carries_the_value_still_resolves() -> None:
    assert HydraSDK._fields_from_text(CENSUS, ["income"])["income"] == CENSUS


def test_a_labelled_value_is_untouched() -> None:
    assert HydraSDK._fields_from_text(LABELLED, ["price"])["price"] == "£51.77"
