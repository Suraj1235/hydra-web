"""C-TABLES-2: a .csv URL is a table even when the server calls it text/plain.

MEASURED LIVE before this shipped, both 200 OK, both real CSV bodies::

    https://people.sc.fsu.edu/~jburkardt/data/csv/airtravel.csv
        content-type: text/csv                  -> 1 table, 12x4      OK
    https://raw.githubusercontent.com/datasciencedojo/datasets/master/titanic.csv
        content-type: text/plain; charset=utf-8 -> 0 tables           BROKEN

Same file format, same ladder, opposite outcome -- because CSV-ness was decided
by the ``Content-Type`` header alone and GitHub (like most object stores) serves
every ``.csv`` as ``text/plain``. A ``.csv`` served as
``application/octet-stream`` was worse still: it matched no structured-text
marker either, so the static rung DECLINED the whole fetch and escalated to a
browser that cannot render a CSV.

The evidence a header withholds is in the URL and in the bytes, and the rule
here uses both: the URL's extension proposes CSV, and ``parse_csv_table``
disposes -- prose never becomes a table no matter what it is called.
"""

from __future__ import annotations

import pytest

from hydra_aci.core.documents.pipeline import UnsupportedDocumentType, convert_document

TITANIC = (
    "PassengerId,Survived,Pclass,Name,Sex,Age,Fare\n"
    '1,0,3,"Braund, Mr. Owen Harris",male,22,7.25\n'
    '2,1,1,"Cumings, Mrs. John Bradley",female,38,71.2833\n'
    "3,1,3,Heikkinen Miss Laina,female,26,7.925\n"
)

AIRTRAVEL = (
    '"Month", "1958", "1959", "1960"\n'
    '"JAN",  340,  360,  417\n'
    '"FEB",  318,  342,  391\n'
)

PROSE = (
    "The quick brown fox jumps over the lazy dog. It did so, repeatedly, and "
    "with evident satisfaction.\n"
    "Nobody, least of all the dog, objected to this arrangement.\n"
    "In time, the practice became a custom, and the custom a law.\n"
)


# ---------------------------------------------------------------------------
# The content-type branch (DATA-10, DOC-36)
# ---------------------------------------------------------------------------


def test_a_csv_declared_as_csv_converts_to_a_table():
    doc = convert_document(AIRTRAVEL.encode(), "text/csv")
    assert doc.structure["table_count"] == 1
    assert doc.structure["table_shapes"] == [[2, 4]]
    assert doc.tables[0].headers == ["Month", "1958", "1959", "1960"]


def test_a_csv_url_served_as_text_plain_is_still_a_table():
    """GitHub raw serves every .csv as text/plain. Measured, live."""
    doc = convert_document(
        TITANIC.encode(),
        "text/plain; charset=utf-8",
        source_url="https://raw.githubusercontent.com/x/y/master/titanic.csv",
    )
    assert doc.structure["table_count"] == 1
    assert doc.tables[0].headers[:3] == ["PassengerId", "Survived", "Pclass"]
    assert doc.tables[0].n_rows == 3
    # The quoted comma inside `"Braund, Mr. Owen Harris"` must NOT split a
    # column -- a shifted column is silent wrongness in its purest form.
    assert doc.tables[0].cell(0, "Name") == "Braund, Mr. Owen Harris"
    assert doc.tables[0].cell(0, "Fare") == "7.25"


def test_a_csv_url_served_as_octet_stream_is_still_a_table():
    doc = convert_document(
        TITANIC.encode(),
        "application/octet-stream",
        source_url="https://files.example.org/dl?x=1#frag",
        filename="titanic.csv",
    )
    assert doc.structure["table_count"] == 1


def test_a_tsv_url_is_a_table():
    body = "gene\tchrom\tstart\nBRCA1\t17\t43044295\nTP53\t17\t7668402\n"
    doc = convert_document(
        body.encode(), "application/octet-stream",
        source_url="https://example.org/genes.tsv",
    )
    assert doc.tables[0].headers == ["gene", "chrom", "start"]
    assert doc.tables[0].n_rows == 2


# -- the disposing half: an extension is a PROPOSAL, never a promotion -------


def test_prose_served_as_text_csv_is_refused_not_tabulated():
    """A content-type that lies the other way must not manufacture a table.

    ``UnsupportedDocumentType`` is the honest answer: it lets the ladder's
    structured-text branch still serve the body as text, whereas a one-column
    "table" would let ``n_rows`` answer "how many entries" with a paragraph
    count.
    """
    with pytest.raises(UnsupportedDocumentType):
        convert_document(PROSE.encode(), "text/csv")


def test_a_csv_extension_over_prose_bytes_is_refused():
    with pytest.raises(UnsupportedDocumentType):
        convert_document(
            PROSE.encode(), "text/plain",
            source_url="https://example.org/notes.csv",
        )


def test_a_txt_url_of_comma_prose_is_not_promoted_to_a_table():
    """No extension, no proposal: plain text stays plain text."""
    with pytest.raises(UnsupportedDocumentType):
        convert_document(
            TITANIC.encode(), "text/plain",
            source_url="https://example.org/notes.txt",
        )


def test_a_named_format_beats_a_file_extension():
    """``text/plain`` is "I do not know"; ``application/json`` is "I do know"."""
    body = b'[{"a": 1, "b": 2}, {"a": 3, "b": 4}]'
    with pytest.raises(UnsupportedDocumentType):
        convert_document(
            body, "application/json", source_url="https://x.test/export.csv"
        )


def test_an_html_error_page_served_as_text_csv_is_refused():
    body = b"<!doctype html><html><body><h1>404 Not Found</h1></body></html>"
    with pytest.raises(UnsupportedDocumentType):
        convert_document(body, "text/csv", source_url="https://x.test/a.csv")


def test_a_csv_over_the_row_bound_declines_rather_than_truncating():
    """A count for rows nobody read is the confident-wrong-answer this kills."""
    from hydra_aci.core.documents import tables as table_model

    body = "a,b\n" + "".join(f"{i},{i}\n" for i in range(table_model.MAX_CSV_ROWS + 5))
    with pytest.raises(UnsupportedDocumentType):
        convert_document(body.encode(), "text/csv")


# ---------------------------------------------------------------------------
# The ladder carries it (one owner: convert_document, not a second branch)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# DATA-12 / DATA-26 / DATA-29: the model's answers become REACHABLE
# ---------------------------------------------------------------------------
