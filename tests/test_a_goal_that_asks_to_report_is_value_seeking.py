"""A goal that asks Hydra to REPORT something seeks a value, question mark or not.

`goal_seeks_a_value` switches final-answer synthesis on: when it is False the run
retrieves correctly and then declines to state anything. It said True for a
question mark, a table of phrasings, or an interrogative FIRST word.

MEASURED 2026-09-02 on two walled targets served from the public archive:

    Give the page's title and the names of the first three items listed on it.
        -> False   "final-answer synthesis skipped: goal is not value-seeking"
    Open https://www.wine.com/list/wine/7155 in the browser and give the names
    of the first three wines listed there.
        -> False

129,278 chars of etsy and 56,403 of wine.com were served, and the run stated
nothing. "Name one company hiring ..." was True only because "name" happened to
be in the table.

A RULE rather than more table entries, the way the interrogative-opening rule
was added: a goal is value-seeking when ANY of its clauses opens with a verb
that asks for a report -- give, name, list, tell, report, identify, provide,
return, state, extract, summarize, describe, determine, count, find out -- so
"Open X and give the names of ..." is a question about X's contents, while
"click submit", "add it to the cart" and "check what happens when you click"
remain instructions. Clauses split on commas, semicolons, "and" and "then".
"""
from __future__ import annotations

import pytest

from hydra_aci.text_scoring import goal_seeks_a_value


@pytest.mark.parametrize("goal", [
    "Give the page's title and the names of the first three items listed on it.",
    "Open https://www.wine.com/list/wine/7155 in the browser and give the names of the first three wines listed there.",
    "Go to the pricing page, then list every plan and its monthly price",
    "Open the About page and tell me who the CEO is",
    "Visit the repo and report the latest release version",
    "Navigate to the schedule; identify the first departure after 9am",
    "Search for ceramic mugs and summarize the top three results",
    "open the product page and extract the UPC",
    "Load the results and count how many are marked remote",
    # OB06, measured 2026-09-02: the interrogative sits in the SECOND clause, so the
    # first-word rule never saw it -- no answer was demanded, none was composed.
    "According to RFC 9110, the current HTTP Semantics standard, what does it mean for an HTTP request method to be idempotent",
    "Open the schedule page, then which departure is the first after 9am",
])
def test_a_report_clause_makes_the_goal_value_seeking(goal):
    assert goal_seeks_a_value(goal) is True, goal


@pytest.mark.parametrize("goal", [
    "click submit",
    "add the Sauce Labs Onesie to the cart and check out",
    "check what happens when you click submit",
    "log in with the test account and save the settings",
    "scroll to the bottom of the page",
    "fill the contact form with the given details and send it",
])
def test_an_instruction_with_no_report_clause_is_not(goal):
    assert goal_seeks_a_value(goal) is False, goal


@pytest.mark.parametrize("goal", [
    "what is the capital of Peru",
    "who founded SpaceX",
    "How much does the basic plan cost?",
    "Name one company hiring for a Python Developer role in India",
])
def test_the_existing_rules_still_hold(goal):
    assert goal_seeks_a_value(goal) is True, goal


def test_a_report_verb_buried_mid_clause_is_not_a_report_clause():
    # "the given details" contains "give" as a substring; "sends a report" has "report" as a noun.
    assert goal_seeks_a_value("fill the form with the given details and submit it") is False
    assert goal_seeks_a_value("open the page that sends a report to the admin and click accept") is False
