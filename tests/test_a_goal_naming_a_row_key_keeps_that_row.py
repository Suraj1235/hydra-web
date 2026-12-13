"""A goal that names a row's key must keep THAT row.

Half of this defect is fixed: `_HTMLToMarkdown` now delimits `td`/`th` cells, so
a table row survives as `22 | Jod | 2024-04-24 | Active LTS` instead of one
run-on string. MEASURED live immediately after, R13 still failed, and the
evidence shows exactly why:

    [v 26 ](...)| - | May 05, 2026 | Aug 03, 2026 | Current | Details
    [v 25 ](...)| - | Oct 15, 2025 | Mar 31, 2026 | EOL | Details
    [v 24 ](...)| ...

The row is now DELIMITED but not SELECTED. Every row survives, the answer is a
table dump, and the one row the question is about ("Node.js 22") has no better
claim on the budget than the twenty rows it is not about.

Retention today is value-SHAPE driven: `retain_value_lines` keeps a line because
it contains something date-shaped or number-shaped. That cannot express "the row
whose first cell is 22", which is what a lookup actually is. And ranking cannot
do it either -- `rank_lines` scores token overlap, and every row in a release
table shares nearly all its tokens with every other row, so IDF flattens them to
near-identical scores.

The missing idea is the KEY. A lookup names one: "Node.js 22", "the EUR row",
"the 500GB model". A line that contains the key AND a cell delimiter is the row
that answers the question, and it is worth more than a line that merely has the
right shape.

Bounded so it cannot become a second ranking system:
  * only lines that look like table rows (they carry the cell delimiter), so
    prose is untouched;
  * the key must appear as a whole token, not a substring -- "22" must not match
    "2022" or "v2.2.1", which is the trap that has cost live failures for
    compare/comparison, order/author order, version/conversion and time/times;
  * a bounded number of rows, so a 500-row table cannot become the answer.
"""
from __future__ import annotations

import pytest

from hydra_aci.text_scoring import key_anchored_rows

NODE_TABLE = [
    "Version | Codename | Release date | LTS start | Status",
    "[v 26 ](https://nodejs.org/x)| - | May 05, 2026 | Aug 03, 2026 | Current",
    "[v 24 ](https://nodejs.org/y)| Krypton | Apr 22, 2025 | Oct 28, 2025 | LTS",
    "[v 22 ](https://nodejs.org/z)| Jod | Apr 24, 2024 | Oct 29, 2024 | LTS",
    "[v 20 ](https://nodejs.org/w)| Iron | Apr 18, 2023 | Oct 24, 2023 | Maint",
    "Node.js is a JavaScript runtime built on Chrome's V8 engine.",
]


def test_the_row_the_goal_names_is_kept():
    rows = key_anchored_rows(NODE_TABLE, "What is the codename of the Node.js 22 release line?")
    joined = " ".join(rows)
    assert "Jod" in joined, f"the row the question is about was not kept: {rows}"


def test_the_rows_it_does_not_name_are_not_kept():
    rows = key_anchored_rows(NODE_TABLE, "What is the codename of the Node.js 22 release line?")
    joined = " ".join(rows)
    assert "Krypton" not in joined and "Iron" not in joined, rows


def test_a_number_key_does_not_match_a_longer_number():
    """`22` must not match `2022`, `v2.2.1` or `1220`. The substring trap."""
    lines = [
        "22 | Jod | 2024",
        "2022 | NotAKey | 2019",
        "1220 | AlsoNot | 2018",
    ]
    rows = key_anchored_rows(lines, "codename for release 22")
    assert any("Jod" in r for r in rows)
    assert not any("NotAKey" in r or "AlsoNot" in r for r in rows)


def test_prose_is_never_treated_as_a_row():
    """Only lines carrying a cell delimiter can be rows -- otherwise every
    sentence mentioning the key would be 'the row'."""
    rows = key_anchored_rows(NODE_TABLE, "tell me about Node.js 22")
    assert all("|" in r for r in rows), rows


def test_a_goal_naming_no_key_keeps_nothing():
    assert key_anchored_rows(NODE_TABLE, "what is this page about") == []


def test_a_page_with_no_tables_keeps_nothing():
    prose = ["Node.js 22 is a release line.", "It entered LTS in October 2024."]
    assert key_anchored_rows(prose, "codename of Node.js 22") == []


def test_the_result_is_bounded():
    many = [f"{i} | name{i} | 2020" for i in range(500)]
    rows = key_anchored_rows(many + ["7 | seven | 2021"], "what is row 7")
    assert len(rows) <= 5, f"a large table became the answer: {len(rows)} rows"


@pytest.mark.parametrize(
    "goal,expected",
    [
        ("what is the EUR exchange rate", "0.92"),
        ("price of the 500GB model", "$149"),
    ],
)
def test_it_generalises_to_any_lookup(goal, expected):
    """The class: any key-column to value-column join, on any site."""
    lines = [
        "Currency | Rate",
        "USD | 1.00",
        "EUR | 0.92",
        "Model | Price",
        "250GB | $99",
        "500GB | $149",
    ]
    rows = key_anchored_rows(lines, goal)
    assert any(expected in r for r in rows), rows
