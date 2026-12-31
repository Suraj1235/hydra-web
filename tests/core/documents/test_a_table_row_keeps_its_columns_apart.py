"""A table row must survive as columns, not as one run-on string.

INVESTIGATED rather than guessed. `_HTMLToMarkdown._BLOCK_TAGS` contains `tr`,
`table`, `thead` and `tbody` -- each forcing a newline -- but NOT `td` or `th`,
and there is no branch for cell tags anywhere in `handle_starttag` /
`handle_endtag`. Adjacent cells are joined by the single trailing space
`handle_data` appends, so a row arrives as:

    22 Jod 2024-04-24 2027-04-30 Active LTS

Nothing marks which substring is the version, which is the codename and which
are the dates. A grep across the whole package for table/row/column/colspan/th
found only SQLite schemas and unrelated idioms: no HTML-table-aware extraction
exists at all.

MEASURED consequence on R13 -- "what is the LTS codename of the Node.js 22
release line" -- across repeated runs:

    "The Node.js 22 release line does not yet have a codename, as it will enter
     long-term support (LTS) in October, at which point it will be designated
     one (source: nodejs.org)."

A confident, fluent, WRONG claim. The codename is in a cell of the row whose
version cell says 22, and that cell was never separately addressable, so nothing
could contradict the model's prior.

This is the most universal shape in web reading: price-by-date, spec-by-model,
rate-by-currency, changelog rows, comparison matrices, Wikipedia infoboxes --
every one is a join from a key column to a value column in the same row. Losing
the boundary loses the join.

Scoped strictly to real `<table>` descendants. Modern layouts fake tables with
CSS grid on `<div>`s, and gluing delimiters into those would join unrelated
neighbouring text -- so the delimiter follows the tag, not the appearance.
"""
from __future__ import annotations

from hydra_aci.core.documents.html import _HTMLToMarkdown


def _md(html: str) -> str:
    p = _HTMLToMarkdown(base_url="about:blank")
    p.feed(html)
    p.close()
    return p.markdown


NODE_TABLE = """
<table>
  <thead><tr><th>Version</th><th>Codename</th><th>Release date</th><th>Status</th></tr></thead>
  <tbody>
    <tr><td>24</td><td>Krypton</td><td>2025-04-22</td><td>Current</td></tr>
    <tr><td>22</td><td>Jod</td><td>2024-04-24</td><td>Active LTS</td></tr>
    <tr><td>20</td><td>Iron</td><td>2023-04-18</td><td>Maintenance</td></tr>
  </tbody>
</table>
"""


def test_cells_in_one_row_are_separated():
    out = _md(NODE_TABLE)
    assert "22 | Jod" in out, (
        f"the version and codename cells are indistinguishable: {out!r}"
    )


def test_the_row_stays_on_one_line():
    """The join is only usable if the key and the value are on the SAME line --
    the retention machinery downstream is line-atomic."""
    row = next(ln for ln in _md(NODE_TABLE).splitlines() if "Jod" in ln)
    assert "22" in row and "2024-04-24" in row


def test_each_row_is_its_own_line():
    out = _md(NODE_TABLE)
    jod = next(ln for ln in out.splitlines() if "Jod" in ln)
    assert "Krypton" not in jod and "Iron" not in jod, (
        f"two rows were merged into one line: {jod!r}"
    )


def test_header_cells_are_separated_too():
    out = _md(NODE_TABLE)
    header = next(ln for ln in out.splitlines() if "Codename" in ln)
    assert "Version | Codename" in header


def test_a_cell_containing_a_link_still_delimits():
    html = """<table><tr>
      <td><a href="https://nodejs.org/x">v22</a></td><td>Jod</td>
    </tr></table>"""
    out = _md(html)
    assert "|" in out and "Jod" in out


def test_an_empty_cell_does_not_swallow_its_neighbours():
    html = "<table><tr><td>22</td><td></td><td>Jod</td></tr></table>"
    out = _md(html)
    row = next(ln for ln in out.splitlines() if "Jod" in ln)
    assert "22" in row and "Jod" in row


# -- everything that is NOT a table is untouched ----------------------------


def test_non_table_markup_is_unchanged():
    """CSS-grid layouts fake tables with divs. A delimiter there would glue
    unrelated neighbouring text together."""
    html = "<div><div>alpha</div><div>beta</div></div>"
    assert "|" not in _md(html)


def test_ordinary_prose_is_unchanged():
    html = "<p>The release was published in April 2010 by the maintainers.</p>"
    out = _md(html)
    assert "|" not in out
    assert "published in April 2010" in out


def test_a_list_is_unchanged():
    html = "<ul><li>first</li><li>second</li></ul>"
    assert "|" not in _md(html)
