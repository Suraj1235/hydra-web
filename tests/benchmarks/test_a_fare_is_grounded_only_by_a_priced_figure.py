"""A fare is grounded by a PRICED figure on the page, not by any digits near any price.

The 2026-09 fix to `_fare_grounded` removed the answer from the haystack, so an
invented fare with empty retrieved content fails. The adversarial verifier of
that fix found the remaining gap: the currency mark and the figure were matched
INDEPENDENTLY anywhere in the page. "Delta Flight 199 nonstop, bag fee $35"
therefore grounded an answer of "$199" -- the flight NUMBER supplied the digits
and an unrelated fee supplied the currency mark. And "$199.50" was grounded by a
page saying "$199", because the capture stopped at the decimal point.

The rule: the answer's figure must appear on the page AS A PRICE -- currency mark
adjacent to that very figure -- compared numerically so a rendering difference
("$199" vs "$199.00", "₹16,975" vs "₹16975") is not a different fare, while a
different amount ("$199.50" vs "$199") is.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from benchmarks.realsite_board import _fare_grounded  # noqa: E402


def test_a_flight_number_plus_an_unrelated_fee_does_not_ground_a_fare():
    page = "Delta Flight 199 nonstop JFK-LAX. Checked bag fee $35. Book now."
    assert _fare_grounded("$199 nonstop Delta", page) is False


def test_a_fare_with_cents_is_not_grounded_by_the_whole_dollar_price():
    assert _fare_grounded("$199.50", "Lowest fare today: $199") is False


def test_a_whole_dollar_fare_is_grounded_by_the_same_price_with_cents():
    assert _fare_grounded("$199", "Lowest fare today: $199.00") is True


def test_a_thousands_separator_is_a_rendering_difference_not_a_different_fare():
    assert _fare_grounded("₹16975 one way", "Fare ₹16,975 · taxes included") is True
    assert _fare_grounded("₹16,975", "Fare ₹16975") is True


def test_a_page_with_a_different_price_still_grounds_nothing():
    assert _fare_grounded("$199", "Lowest fare today: $299") is False


def test_empty_retrieved_content_grounds_nothing():
    assert _fare_grounded("$199 nonstop Delta", "") is False


def test_the_priced_figure_grounds_the_fare():
    assert _fare_grounded("$199 nonstop Delta", "Delta JFK-LAX from $199 one way") is True
