"""C19 was graded by `contains(["upc","poetry"])` -- against its OWN goal text.

MEASURED at dece2b9, handing the class its goal back verbatim as the answer:

    C19 verifier(goal_text_as_answer) -> True
        (required=['upc', 'poetry'] found=['upc', 'poetry'])

The goal at `realsite_board.py:2101-2105` reads "(7) record its UPC" and
"(9) open the Poetry category", so both required tokens are in the QUESTION.
An agent that restates the task and does nothing else scored a pass on an
eleven-step navigation class -- the worst instance of the substring-verifier
class on the board, and the last one open after C14/C20/C25/C5/C21/C4 were
rebuilt.

Graded on the two findings that only real navigation can produce: a books.toscrape
UPC (the 16-hex-char token in the product-information table) and the number of
books in the Poetry category. Both are GROUND TRUTH on a frozen scraping sandbox,
fetched live while writing this:

    https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html
        <th>UPC</th><td>a897fe39b1053632</td>
    https://books.toscrape.com/catalogue/category/books/poetry_23/index.html
        19 product_pod entries
"""
from __future__ import annotations

import asyncio

import benchmarks.realsite_board as board


def _c19():
    return {t.n: t for t in board.build_tasks()}["C19"]


def _grade(answer):
    return asyncio.run(_c19().verifier(answer, {}))


def test_the_goal_text_itself_is_not_an_answer():
    """THE HOLE: the required tokens were both in the question."""
    ok, evidence = _grade(_c19().goal)

    assert ok is False, f"C19 accepted its own goal text as the answer: {evidence}"


def test_restating_the_task_is_not_an_answer():
    restatement = (
        "I opened the Travel category, noted the cheapest book, opened Mystery, "
        "recorded its UPC, and then opened the Poetry category and counted the books."
    )

    ok, evidence = _grade(restatement)

    assert ok is False, evidence


def test_a_real_four_finding_summary_passes():
    answer = (
        "Travel: the cheapest book is 'Under the Tuscan Sun' at 37.33 pounds. "
        "Mystery: a 5-star title is 'Sharp Objects', UPC e00eb4fd7b871a48. "
        "Poetry lists 19 books."
    )

    ok, evidence = _grade(answer)

    assert ok is True, evidence


def test_the_count_may_be_written_as_a_word():
    """Pinning one notation is the OB03 defect (a correct GiB answer failed for
    writing 1024^3 rather than 2^30). 'nineteen books' is the same finding."""
    answer = "UPC a897fe39b1053632; the Poetry category holds nineteen books."

    ok, evidence = _grade(answer)

    assert ok is True, evidence


def test_a_upc_without_the_poetry_count_fails():
    answer = "The 5-star Mystery book's UPC is a897fe39b1053632."

    ok, _ = _grade(answer)

    assert ok is False


def test_the_poetry_count_without_a_upc_fails():
    answer = "The Poetry category lists 19 books."

    ok, _ = _grade(answer)

    assert ok is False


def test_a_wrong_poetry_count_fails():
    """Ground truth, not 'some integer': accepting any number would let a
    confident wrong count through, which is the worst outcome available."""
    answer = "UPC a897fe39b1053632, and the Poetry category lists 24 books."

    ok, _ = _grade(answer)

    assert ok is False


def test_a_bare_number_is_not_a_count_claim():
    """'19' appears in prices on the very page being read (19.63). The count has
    to be CLAIMED as a count of books, not merely present in the text."""
    answer = "UPC a897fe39b1053632. Prices in Poetry run from 19.63 to 55.00."

    ok, _ = _grade(answer)

    assert ok is False


def test_saying_the_upc_could_not_be_read_is_not_a_upc():
    answer = "The UPC could not be recorded, but the Poetry category lists 19 books."

    ok, _ = _grade(answer)

    assert ok is False


def test_it_is_still_marked_as_a_contains_verifier():
    """A dump satisfying it must score `dump_grep`, never `answered` -- the
    verifier still reads only the answer string."""
    assert getattr(_c19().verifier, "is_contains_verifier", False) is True
