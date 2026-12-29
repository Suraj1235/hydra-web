"""Reading documents: the matching section for the extractor, and lookups that need no model."""

from __future__ import annotations

import pytest

from hydra_aci.core.spine.textread import listed, lookup, passage

DOC = """# Rate limits

| Plan | Requests per minute |
|---|---|
| Free | 60 |
| Pro | 600 |

# Changelog

## 3.3 (2026-05-12)
- Added: Audit log
## 3.2 (2026-04-10)
- Added: CSV import, Webhooks

# Error codes

- `QB-4012`: Workspace storage quota exceeded
- `QB-4290`: Too many requests
"""


def test_a_named_row_and_a_named_code_are_read_in_code() -> None:
    assert lookup(DOC, "How many API requests per minute does the Pro plan allow?", "integer") == 600
    assert lookup(DOC, "What does error code QB-4012 mean?", "string") == "Workspace storage quota exceeded"
    assert lookup(DOC, "How many requests does the Team plan allow?", "integer") is None


def test_the_passage_is_the_section_that_says_the_rare_words() -> None:
    chosen = passage(DOC, "In which version were webhooks added?")

    assert chosen.startswith("## 3.2") and "Audit log" not in chosen


@pytest.mark.parametrize(("text", "question", "wanted", "value"), [
    ("Household electricity tariffs will rise by 7% from 1 April.", "percentage by which tariffs rise", "number", 7),
    ("Solar generation rose 18 per cent year on year.", "by what percentage did solar rise", "number", 18),
    ("52 cm of fresh snow fell near La Chaux-de-Fonds.", "centimetres of fresh snow", "number", 52),
    ("Refunds within 14 days of a charge.", "how many days for a refund", "integer", 14),
    ("The new tram line opens on 9 March.", "the day of March the new tram line opens", "integer", 9),
    ("The new tram line opens on March 9th, 2027.", "which day of March it opens", "integer", 9),
    ("Your ticket CL-T4821 is resolved.", "the ticket number of my support request", "string", "CL-T4821"),
    ("Your ticket CL-T4821 is resolved. No action is needed.", "whether I need to do anything", "boolean", False),
    ("Action required: you need to confirm your address.", "do I need to do anything", "boolean", True),
])
def test_a_value_the_text_states_in_an_exact_form_needs_no_model(text: str, question: str, wanted: str,
                                                                value: object) -> None:
    assert lookup(text, question, wanted) == value


@pytest.mark.parametrize(("text", "question", "wanted"), [
    ("Rates rose 4% in May and 6% in June.", "percentage by which rates rose", "number"),
    ("The line opens on 3 March; works end on 9 March.", "the day of March it opens", "integer"),
    ("Tickets CL-T4821 and CL-T9000 are open.", "the ticket number", "string"),
    ("Thank you for contacting us.", "whether I need to do anything", "boolean"),
    ("The API allows 60 requests per minute.", "how many minutes does an export take", "integer"),
])
def test_two_candidates_or_no_statement_are_left_to_the_extractor(text: str, question: str, wanted: str) -> None:
    assert lookup(text, question, wanted) is None


CHANGELOG = """# Changelog

## 3.3 (2026-05-12)
- Added: Audit log
- Removed: Webhooks beta
## 3.2 (2026-04-10)
- Added: CSV import, Webhooks
"""


def test_the_version_that_added_a_feature_is_the_one_section_that_says_so() -> None:
    assert lookup(CHANGELOG, "In which version were webhooks added?", "string") == "3.2"
    assert lookup(CHANGELOG, "the Quillbase version that added webhooks", "string") == "3.2"
    assert lookup(CHANGELOG, "the version that added dark mode", "string") is None


def test_releases_and_a_persons_lines_are_read_as_lists() -> None:
    assert listed(CHANGELOG, "list every release with its version and release date") == [
        {"version": "3.3", "date": "2026-05-12"}, {"version": "3.2", "date": "2026-04-10"}]
    notes = "Attendees: Nora, Marco.\n- Nora: book the room\n- Marco: order lunch\n- Nora: send the minutes\n"
    assert listed(notes, "list Nora's action items") == [{"item": "book the room"}, {"item": "send the minutes"}]
    assert listed(notes, "list Ida's action items") is None
    assert listed("1. Water plants\n2. Collect parcel\n", "list the items on the checklist") == [
        {"item": "Water plants"}, {"item": "Collect parcel"}]
    assert listed("We agreed on a few things over lunch.", "list the action items") is None
