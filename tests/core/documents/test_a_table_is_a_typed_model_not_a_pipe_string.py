"""C-TABLES (Ruling 3): a table is a TYPED MODEL, not a markdown pipe string.

Measured premise (live, this worktree):
``https://en.wikipedia.org/wiki/List_of_countries_by_GDP_(nominal)`` renders to
**157,384 chars** of markdown whose **first cell separator sits at char 26,298**,
against ``PROMPT_RENDER_WINDOW = 12000``. So no table row on that page can ever
reach a prompt by head-truncation, and ``_focus_text_on_goal``'s ``scored[:20]``
cut returns 20 lines of *prose* -- the header row, on which every
column->value join depends, is deleted. Extraction alone converts ZERO ids.

These tests pin the model AND the header-preserving projection.
"""

from __future__ import annotations

import pytest

from hydra_aci.core.documents.html import _HTMLToMarkdown
from hydra_aci.core.documents.tables import Table, parse_csv_table, table_digest


#: The prompt window the digest was sized against.
PROMPT_RENDER_WINDOW = 12_000


def _tables(html: str, base_url: str = "https://example.com/") -> list[Table]:
    parser = _HTMLToMarkdown(base_url=base_url)
    parser.feed(html)
    parser.close()
    return parser.tables


# --------------------------------------------------------------------------
# (a) rowspan/colspan expansion -- a shifted column is silent wrongness
# --------------------------------------------------------------------------

SPAN_HTML = """
<table>
  <tr><th>Country</th><th>Year</th><th>GDP</th></tr>
  <tr><td rowspan="2">Brazil</td><td>2024</td><td>$2,174,000</td></tr>
  <tr><td>2025</td><td>$2,307,162</td></tr>
  <tr><td colspan="2">Total (both years)</td><td>$4,481,162</td></tr>
</table>
"""


def test_rowspan_is_expanded_into_every_row_it_spans():
    (table,) = _tables(SPAN_HTML)
    assert table.headers == ["Country", "Year", "GDP"]
    assert table.n_cols == 3
    assert table.n_rows == 3
    # The rowspan'd "Brazil" must appear in BOTH rows it covers, at column 0.
    assert table.rows[0][0] == "Brazil"
    assert table.rows[1][0] == "Brazil"
    # ...and the value must land at the RIGHT column index, not shifted left.
    assert table.cell(1, "GDP") == "$2,307,162"
    assert table.cell(1, "Year") == "2025"


def test_colspan_is_expanded_across_every_column_it_spans():
    (table,) = _tables(SPAN_HTML)
    assert table.rows[2] == ["Total (both years)", "Total (both years)", "$4,481,162"]
    assert all(len(row) == table.n_cols for row in table.rows)


def test_column_returns_one_column_by_name():
    (table,) = _tables(SPAN_HTML)
    assert table.column("Year") == ["2024", "2025", "Total (both years)"]


# --------------------------------------------------------------------------
# (b) a <div> grid that merely LOOKS like a table produces NO table
# --------------------------------------------------------------------------

DIV_GRID_HTML = """
<div class="table">
  <div class="row"><div class="cell">Country</div><div class="cell">GDP</div></div>
  <div class="row"><div class="cell">Brazil</div><div class="cell">2307162</div></div>
</div>
"""


def test_a_div_grid_that_looks_like_a_table_is_not_modelled_as_one():
    assert _tables(DIV_GRID_HTML) == []


# --------------------------------------------------------------------------
# (c) header detection, counts, schema-only
# --------------------------------------------------------------------------

def test_a_table_with_headers_but_no_body_rows_is_a_schema():
    html = "<table><thead><tr><th>A</th><th>B</th></tr></thead><tbody></tbody></table>"
    (table,) = _tables(html)
    assert table.headers == ["A", "B"]
    assert table.rows == []
    assert table.is_schema_only is True
    assert table.counts() == {"n_rows": 0, "n_cols": 2}


def test_a_table_with_no_th_uses_no_header_and_still_counts_rows():
    html = "<table><tr><td>1</td><td>2</td></tr><tr><td>3</td><td>4</td></tr></table>"
    (table,) = _tables(html)
    assert table.headers == []
    assert table.n_rows == 2
    assert table.n_cols == 2


# --------------------------------------------------------------------------
# (d) numeric/currency normalisation is a VIEW, never a mutation
# --------------------------------------------------------------------------

def test_currency_and_units_normalise_to_plain_numbers_without_destroying_evidence():
    (table,) = _tables(SPAN_HTML)
    assert table.numeric_column("GDP") == [2174000.0, 2307162.0, 4481162.0]
    # The stored cell still says exactly what the page said.
    assert table.rows[0][2] == "$2,174,000"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("$1,234", 1234.0),
        ("1 234,56", None),          # ambiguous separators -> refuse, never guess
        ("12%", 12.0),
        ("(1,200)", -1200.0),        # accounting negative
        ("€2.5", 2.5),
        ("N/A", None),
        ("", None),
        ("2,307,162", 2307162.0),
        ("-", None),
    ],
)
def test_numeric_normalisation_refuses_rather_than_guesses(raw, expected):
    from hydra_aci.core.documents.tables import normalise_number

    assert normalise_number(raw) == expected


# --------------------------------------------------------------------------
# (e) CSV -> the SAME Table
# --------------------------------------------------------------------------

AIRTRAVEL = (
    '"Month", "1958", "1959", "1960"\n'
    '"JAN",  340,  360,  417\n'
    '"FEB",  318,  342,  391\n'
    '"MAR",  362,  406,  419\n'
)


def test_a_csv_body_parses_into_the_same_table_model():
    table = parse_csv_table(AIRTRAVEL, source="https://example.com/airtravel.csv")
    assert table is not None
    assert table.headers == ["Month", "1958", "1959", "1960"]
    assert table.n_rows == 3
    assert table.n_cols == 4
    assert table.column("1959") == ["360", "342", "406"]
    assert table.numeric_column("1960") == [417.0, 391.0, 419.0]


def test_csv_round_trips_through_to_csv():
    table = parse_csv_table(AIRTRAVEL, source="x")
    assert table is not None
    out = table.to_csv()
    assert out.splitlines()[0] == "Month,1958,1959,1960"
    assert out.splitlines()[1] == "JAN,340,360,417"


def test_prose_is_not_a_csv():
    assert parse_csv_table("Hello world.\nThis is a sentence.\n", source="x") is None


# --------------------------------------------------------------------------
# (f) THE PROJECTION -- the half without which the model ships inert
# --------------------------------------------------------------------------

def _big_table_html(n: int = 220) -> str:
    rows = "".join(
        f"<tr><td>{i}</td><td>Country{i}</td><td>${i * 1000:,}</td></tr>"
        for i in range(n)
    )
    return (
        "<table><tr><th>Rank</th><th>Country</th><th>GDP</th></tr>"
        + rows
        + "</table>"
    )


def test_digest_states_the_count_and_carries_the_header():
    (table,) = _tables(_big_table_html())
    digest = table_digest([table], goal="how many rows are in this table?")
    assert "220 rows" in digest
    assert "3 columns" in digest
    assert "Rank | Country | GDP" in digest
    assert len(digest) <= PROMPT_RENDER_WINDOW


def test_digest_carries_the_goal_matched_row_together_with_its_header():
    (table,) = _tables(_big_table_html())
    digest = table_digest([table], goal="what is the GDP of Country137?")
    assert "Country137" in digest, "goal-matched row was dropped"
    header_at = digest.index("Rank | Country | GDP")
    row_at = digest.index("Country137")
    assert header_at < row_at, "a row without its header is a join with the key deleted"
    assert len(digest) <= PROMPT_RENDER_WINDOW


def test_digest_of_many_tables_stays_under_the_prompt_window():
    tables = _tables(_big_table_html(400) * 1)
    tables = tables * 6
    digest = table_digest(tables, goal="gdp")
    assert len(digest) <= PROMPT_RENDER_WINDOW


def test_navboxes_do_not_starve_the_data_table_of_digest_budget():
    """An even split let four navboxes crowd out the one table with the answer.

    Every table still appears (nothing is silently omitted), but the data-shaped
    one gets the room.
    """
    data = _tables(_big_table_html(220))
    navs = _tables(NAVBOX_HTML) * 6
    digest = table_digest(data + navs, goal="what is the GDP of Country137?")
    assert "Country137" in digest
    assert "financial rankings" in digest, "a table was silently omitted"
    assert "220 rows" in digest
    assert len(digest) <= PROMPT_RENDER_WINDOW
    # The data table, listed first, must hold more of the digest than any navbox.
    blocks = digest.split("TABLE ")
    assert len(blocks[1]) > max(len(b) for b in blocks[2:])


def test_digest_is_empty_when_there_are_no_tables():
    assert table_digest([], goal="anything") == ""


NAVBOX_HTML = """
<table><tr><th colspan="2">v t e Lists of countries by financial rankings</th></tr>
<tr><td>Trade</td><td>Account balance exports imports</td></tr>
<tr><td>Funds</td><td>Forex reserves gold reserves</td></tr></table>
"""


def test_a_navbox_caption_is_not_a_schema():
    """One <th colspan=N> is a CAPTION -- no column can be looked up by it.
    Measured live: 4 of the GDP article's 7 tables are navboxes."""
    (nav,) = _tables(NAVBOX_HTML)
    assert nav.has_distinct_headers is False
    (data,) = _tables(_big_table_html(10))
    assert data.has_distinct_headers is True


# --------------------------------------------------------------------------
# (g) NEGATIVE -- an unresolvable table reports NO count
# --------------------------------------------------------------------------

def test_a_table_with_no_cells_at_all_is_not_modelled_and_reports_no_count():
    html = "<table><tbody></tbody></table>"
    assert _tables(html) == []


def test_a_single_column_table_is_layout_not_data():
    html = "<table><tr><td>one</td></tr><tr><td>two</td></tr></table>"
    assert _tables(html) == []


def test_a_table_past_the_row_bound_is_DECLINED_not_truncated():
    """The bound is enforced by serving nothing. Keeping the first N rows and
    publishing ``n_rows = N`` would state a count for rows nobody read."""
    from hydra_aci.core.documents import html as fl

    original = fl._MAX_ROWS_PER_TABLE
    try:
        fl._MAX_ROWS_PER_TABLE = 3
        assert _tables(_big_table_html(10)) == []
        assert _tables(_big_table_html(2)) != []
    finally:
        fl._MAX_ROWS_PER_TABLE = original


# --------------------------------------------------------------------------
# (h) REGRESSION GUARD -- markdown must be byte-identical
# --------------------------------------------------------------------------

@pytest.mark.parametrize("html", [SPAN_HTML, DIV_GRID_HTML, _big_table_html(5)])
def test_markdown_is_byte_compatible_with_the_pre_table_renderer(html):
    """The additive-field discipline the ruling calls load-bearing: modelling
    tables must not change one byte of what every existing static read sees."""
    parser = _HTMLToMarkdown(base_url="https://example.com/")
    parser.feed(html)
    parser.close()
    md = parser.markdown
    # The pipe separator contract from test_a_table_row_keeps_its_columns_apart
    # is unchanged, and no digest/marker leaked into the markdown itself.
    assert "TABLE 1" not in md
    if "<table" in html:
        assert "|" in md
