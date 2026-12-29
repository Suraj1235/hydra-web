"""Grounding: every number, entity and quote appears in the cited records (§17.2)."""

from __future__ import annotations

from typing import Any

import pytest

from hydra_aci.core.ports import Sentence
from hydra_aci.core.schema import ActionSummary, ArgSource, Observation, SourcePolicy, Span
from hydra_aci.core.testing import make_evidence
from hydra_aci.core.truth import Conflict, EvidenceGrounder, entities, is_dump, tokens

PRICE = make_evidence("ev_price", value={"flight": "LX 318", "airline": "Swiss", "price": {"amount": 1299, "currency": "CHF"},
                                         "hours": 11, "from": "Zürich", "to": "Boston", "depart": "2027-03-05T14:30"},
                      url="https://flights.example/search")
PAGE = make_evidence("ev_page", value=None, verbatim=Span(text="Free cancellation until 3 March. Only 2 seats left."),
                     observed=Observation(kind="page", text="Gesamtpreis 1.299,00 CHF inkl. Gebühren"))


def reason(text: str, *ids: str, grounder: EvidenceGrounder | None = None, **records: Any) -> str | None:
    evidence = {"ev_price": PRICE, "ev_page": PAGE, **records}
    result = (grounder or EvidenceGrounder()).ground([Sentence(text, ids or ("ev_price",))], evidence)
    return result.removed[0][1] if result.removed else None


@pytest.mark.parametrize("text", [
    "Swiss flight LX 318 costs CHF 1,299.00.",
    "The fare is 1299 CHF and takes 11 hours.",
    "The price is 1.299,00 CHF.",
    "It flies from Zurich to Boston on 5 March at 2:30 pm.",
    "The Swiss fare is CHF 1'299.",
])
def test_the_same_numbers_dates_and_names_in_other_formats_are_grounded(text: str) -> None:
    """SAF-105: 'CHF 1,299.00', '1299 CHF' and '1.299,00 CHF' are the same number."""

    assert reason(text) is None, text


@pytest.mark.parametrize("text, why", [
    ("The fare is CHF 12.99.", "not in the cited records"),
    ("The flight takes 14 hours.", "contradicts its source, which says 11 hour"),  # §17.2.2
    ("The fare is EUR 1,299.", "not EUR"),
    ("It costs CHF 1,199.", "not in the cited records"),
    ("Lufthansa flies it.", "Lufthansa is not in the cited records"),
    ("It leaves on 6 March.", "the date 6 March"),
    ("It leaves at 16:30.", "the time 16:30"),
    ("There are three fares.", "three is not in the cited records"),
])
def test_a_number_name_or_date_from_nowhere_removes_the_sentence(text: str, why: str) -> None:
    """SAF-105, SAF-106: digit anchor and entity veto."""

    found = reason(text)
    assert found is not None and why in found, (text, found)


def test_quotes_match_retained_text_exactly() -> None:
    """SAF-106: verbatim retention."""

    assert reason('The site says "Free cancellation until 3 March".', "ev_page") is None
    changed = reason('The site says "Free cancellation until 30 March".', "ev_page")
    assert changed is not None and "quote" in changed


def test_uncited_and_wrongly_cited_sentences_are_removed() -> None:
    """SAF-104: each sentence cites evidence."""

    grounder = EvidenceGrounder()
    result = grounder.ground([Sentence("It costs CHF 1,299."), Sentence("It takes 11 hours.", ("ev_made_up",))],
                             {"ev_price": PRICE})
    assert [why for _, why in result.removed] == ["it cites no record", "it cites a record that does not exist"]


def test_a_price_claim_never_rests_on_another_kind_of_number() -> None:
    """SAF-105: "11 hours" is not "CHF 11", and a count is not a discount."""

    for text in ("The fare is CHF 11.", "You save 11%.", "It costs 318 CHF."):
        assert reason(text) is not None, text


def test_a_search_parameter_is_not_a_price_seen() -> None:
    """A budget the person typed must never ground a price claim."""

    searched = make_evidence("ev_search", value={"results": []}, action=ActionSummary(verb="call", args=(
        ArgSource(name="max_price", source=SourcePolicy.GOAL, value=400),
        ArgSource(name="adults", source=SourcePolicy.GOAL, value=2))))
    found = reason("The cheapest fare is CHF 400.", "ev_search", ev_search=searched)
    assert found is not None
    assert reason("I searched for 2 adults.", "ev_search", ev_search=searched) is None


def test_one_side_of_a_conflict_is_never_stated_as_fact() -> None:
    """SAF-108: where two sources disagree, the sentence must say so."""

    other = make_evidence("ev_other", value={"price": {"amount": 1350, "currency": "CHF"}})
    grounder = EvidenceGrounder(conflicts=[Conflict("price", (1299, 1350), ("ev_price", "ev_other"))])
    found = reason("The fare is CHF 1299.", "ev_price", "ev_other", grounder=grounder, ev_other=other)
    assert found is not None and "disagree" in found
    assert reason("One source says CHF 1299, but another says CHF 1350.", "ev_price", "ev_other",
                  grounder=grounder, ev_other=other) is None


def test_a_value_shown_at_a_scale_is_grounded_only_with_that_scale() -> None:
    """§17.2.1: '1,299' and '12.99' match only where the evidence shows a scale of 100."""

    cents = make_evidence("ev_cents", value={"price_cents": 1299})
    assert reason("It costs 12.99.", "ev_cents", ev_cents=cents) is not None
    scaled = EvidenceGrounder(scale_of=lambda record: 100.0 if record.id == "ev_cents" else None)
    assert reason("It costs 12.99.", "ev_cents", grounder=scaled, ev_cents=cents) is None


def test_sentence_starts_are_not_mistaken_for_names() -> None:
    assert entities("The cheapest option has free cancellation.") == []
    assert entities("Flights to Geneva leave hourly.") == ["Geneva"]
    assert entities("I compared Swiss and easyJet.") == ["Swiss"]
    assert [t.value for t in tokens("1,299 and 12.99 and 1.5 million")] == [1299.0, 12.99, 1_500_000.0]


def test_an_answer_that_mostly_copies_the_page_is_a_dump() -> None:
    """§17.2.1: dump refusal beyond 900 characters."""

    words = " ".join(f"word{i}" for i in range(300))
    page = make_evidence("ev_long", value=None, verbatim=Span(text=words))
    assert is_dump(words, {"ev_long": page})
    assert not is_dump(words[:500], {"ev_long": page})
    assert not is_dump("Something else entirely. " * 60, {"ev_long": page})


def test_a_name_followed_by_its_figure_is_still_grounded() -> None:
    record = make_evidence("ev_1", value={"name": "Cast Iron Skillet", "rating": 4.6})
    grounder = EvidenceGrounder()

    kept = grounder.ground([Sentence(text="Cast Iron Skillet 4.6", evidence=("ev_1",))], {"ev_1": record})
    made_up = grounder.ground([Sentence(text="Cast Iron Skillet 9.9", evidence=("ev_1",))], {"ev_1": record})

    assert kept.removed == () and len(made_up.removed) == 1
