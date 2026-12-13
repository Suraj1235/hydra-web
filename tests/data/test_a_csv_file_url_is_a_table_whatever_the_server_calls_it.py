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

from hydra_aci.data.document_pipeline import (
    UnsupportedDocumentType,
    convert_document,
)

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
    from hydra_aci.data import table_model

    body = "a,b\n" + "".join(f"{i},{i}\n" for i in range(table_model.MAX_CSV_ROWS + 5))
    with pytest.raises(UnsupportedDocumentType):
        convert_document(body.encode(), "text/csv")


# ---------------------------------------------------------------------------
# The ladder carries it (one owner: convert_document, not a second branch)
# ---------------------------------------------------------------------------


class _Resp:
    def __init__(self, body: bytes, content_type: str, url: str) -> None:
        self.body = body
        self.url = url
        self.status_code = 200
        self.headers = {"content-type": content_type}
        self.truncated = False

    @property
    def text(self) -> str:
        return self.body.decode()


def test_the_static_rung_models_a_text_plain_csv_url():
    from hydra_aci.data.fetch_ladder import FetchLadder

    resp = _Resp(
        TITANIC.encode(), "text/plain; charset=utf-8",
        "https://raw.githubusercontent.com/x/y/master/titanic.csv",
    )
    result = FetchLadder._document_result(resp, "text/plain; charset=utf-8")
    assert result is not None
    assert len(result.tables) == 1
    assert result.tables[0].n_rows == 3
    assert result.metadata["table_count"] == 1
    assert result.metadata["table_shapes"] == [[3, 7]]


def test_a_csv_body_never_leaks_a_table_object_into_metadata():
    """``metadata`` is logged and JSON-rendered; a dataclass in it is a crash."""
    import json

    from hydra_aci.data.fetch_ladder import FetchLadder

    resp = _Resp(AIRTRAVEL.encode(), "text/csv", "https://x.test/a.csv")
    result = FetchLadder._document_result(resp, "text/csv")
    assert result is not None
    json.dumps(result.metadata)


# ---------------------------------------------------------------------------
# DATA-12 / DATA-26 / DATA-29: the model's answers become REACHABLE
# ---------------------------------------------------------------------------


def test_scrape_can_ask_for_tables_and_csv(monkeypatch):
    """``to_csv``/``numeric_column``/``counts`` had ZERO production callers.

    Five unreachable paths have already been found in this repo; a typed model
    nothing can ask for would have been the sixth. ``scrape`` is the existing
    format-selecting owner, so this costs no new tool and no driver tokens.
    """
    import asyncio

    from hydra_aci.data.fetch_ladder import FetchResult
    from hydra_aci.data.provenance import Provenance
    from hydra_aci.data.table_model import Table
    from hydra_aci.sdk import HydraSDK

    table = Table(
        headers=["Country", "Population", "GDP"],
        rows=[["Brazil", "203,080,756", "$2,307,162"],
              ["India", "1,428,627,663", "$3,732,224"]],
        source="https://x.test/t",
        origin="html",
    )

    async def _fake(self, url, **kwargs):
        return FetchResult(
            markdown="body",
            tables=[table],
            metadata={"table_count": 1},
            provenance=Provenance(
                method="static", source_url=url, fetched_at=0.0, status=200,
                engine="httpx",
            ),
        )

    monkeypatch.setattr(HydraSDK, "_fetch_document_via_ladder", _fake)
    sdk = HydraSDK()
    out = asyncio.run(sdk.scrape("https://x.test/t", formats=("tables", "csv")))

    assert out["tables"][0]["n_rows"] == 2
    assert out["tables"][0]["n_cols"] == 3
    assert out["tables"][0]["columns"] == ["Country", "Population", "GDP"]
    assert out["tables"][0]["rows"][0][0] == "Brazil"
    # DATA-26: the plain number is a VIEW. The stored cell is untouched.
    assert out["tables"][0]["numeric"]["Population"] == [203080756.0, 1428627663.0]
    assert out["tables"][0]["numeric"]["GDP"] == [2307162.0, 3732224.0]
    assert "Country" not in out["tables"][0]["numeric"]
    assert out["tables"][0]["rows"][0][2] == "$2,307,162"
    # DATA-12
    assert out["csv"][0].startswith("Country,Population,GDP\r\n") or out["csv"][
        0
    ].startswith("Country,Population,GDP\n")
    assert "203,080,756" in out["csv"][0]


def test_scrape_reports_no_tables_rather_than_omitting_the_key(monkeypatch):
    """An absent key reads as "I did not look". Zero tables is a fact."""
    import asyncio

    from hydra_aci.data.fetch_ladder import FetchResult
    from hydra_aci.data.provenance import Provenance
    from hydra_aci.sdk import HydraSDK

    async def _fake(self, url, **kwargs):
        return FetchResult(
            markdown="body",
            provenance=Provenance(
                method="static", source_url=url, fetched_at=0.0, status=200,
                engine="httpx",
            ),
        )

    monkeypatch.setattr(HydraSDK, "_fetch_document_via_ladder", _fake)
    sdk = HydraSDK()
    out = asyncio.run(sdk.scrape("https://x.test/t", formats=("tables",)))
    assert out["tables"] == []
