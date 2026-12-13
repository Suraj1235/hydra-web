"""W4-docs / Ruling 6 (C-DOCS): format COVERAGE over the already-wired
document pipeline.

Every test here names one census id and one user ask:

* DOC-42 -- "read this PDF on my computer" (a ``file://`` URL or a plain path)
* DOC-22 -- "how many pages is this Word doc?"
* DOC-24 -- "get the headings/outline of a Word doc"
* DOC-30 -- "list the sheet names/count"
* DOC-29 -- "read all sheets" (with a boundary, in workbook order)
* DOC-34 -- "show me an actual date, not a weird serial number"
* DOC-10 -- "what links does this PDF contain?"
"""
from __future__ import annotations

import asyncio
import io
import zipfile
import zlib

import pytest

from hydra_aci.data import document_pipeline
from hydra_aci.data.fetch_ladder import FetchLadder, names_a_local_file
from hydra_aci.runtime.dependency_mode import DependencyMode

DOCX_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_CT = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_R = "http://schemas.openxmlformats.org/package/2006/relationships"


# ---------------------------------------------------------------------------
# builders
# ---------------------------------------------------------------------------


def _docx_with_headings(pages: int | None = 3) -> bytes:
    """A DOCX shaped like Word's own output: a styles part naming the built-in
    heading styles, an app.xml carrying <Pages>, and paragraphs referencing
    those styles by id.
    """
    body = (
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Chapter One</w:t></w:r></w:p>'
        "<w:p><w:r><w:t>Body prose under chapter one.</w:t></w:r></w:p>"
        '<w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>Section 1.1</w:t></w:r></w:p>'
        "<w:p><w:r><w:t>More body prose.</w:t></w:r></w:p>"
    )
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W}"><w:body>{body}</w:body></w:document>'
    )
    styles_xml = (
        f'<w:styles xmlns:w="{_W}">'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/></w:style>'
        "</w:styles>"
    )
    app_xml = (
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        + (f"<Pages>{pages}</Pages>" if pages is not None else "")
        + "<Words>420</Words></Properties>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", document_xml)
        zf.writestr("word/styles.xml", styles_xml)
        zf.writestr("docProps/app.xml", app_xml)
        zf.writestr("[Content_Types].xml", "<Types/>")
    return buf.getvalue()


def _sheet_xml(rows: list[list[tuple[str, str, str]]]) -> str:
    """*rows* is a list of rows; each cell is (t_attr, s_attr, v_text)."""
    out = [f'<worksheet xmlns="{_S}"><sheetData>']
    for row in rows:
        out.append("<row>")
        for kind, style, value in row:
            attrs = ""
            if kind:
                attrs += f' t="{kind}"'
            if style:
                attrs += f' s="{style}"'
            out.append(f"<c{attrs}><v>{value}</v></c>")
        out.append("</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def _xlsx_workbook(sheets: list[tuple[str, str]], *, parts: dict[str, str]) -> bytes:
    """*sheets* is [(display name, sheet part filename)] in WORKBOOK order."""
    sheet_tags = "".join(
        f'<sheet name="{name}" sheetId="{i + 1}" r:id="rId{i + 1}"/>'
        for i, (name, _part) in enumerate(sheets)
    )
    workbook_xml = (
        f'<workbook xmlns="{_S}" xmlns:r="{_R}"><sheets>{sheet_tags}</sheets></workbook>'
    )
    rel_tags = "".join(
        f'<Relationship Id="rId{i + 1}" Type="{_R}/worksheet" Target="worksheets/{part}"/>'
        for i, (_name, part) in enumerate(sheets)
    )
    rels_xml = f'<Relationships xmlns="{_PKG_R}">{rel_tags}</Relationships>'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        for name, body in parts.items():
            zf.writestr(name, body)
        zf.writestr("[Content_Types].xml", "<Types/>")
    return buf.getvalue()


def _two_sheet_xlsx() -> bytes:
    shared = (
        f'<sst xmlns="{_S}"><si><t>Revenue</t></si><si><t>Headcount</t></si></sst>'
    )
    return _xlsx_workbook(
        [("Revenue", "sheet1.xml"), ("Headcount", "sheet2.xml")],
        parts={
            "xl/sharedStrings.xml": shared,
            "xl/worksheets/sheet1.xml": _sheet_xml([[("s", "", "0"), ("", "", "100")]]),
            "xl/worksheets/sheet2.xml": _sheet_xml([[("s", "", "1"), ("", "", "7")]]),
        },
    )


def _eleven_sheet_xlsx() -> bytes:
    """Eleven sheets: filename order puts sheet10/sheet11 before sheet2."""
    sheets = [(f"Tab{i}", f"sheet{i}.xml") for i in range(1, 12)]
    parts = {
        f"xl/worksheets/sheet{i}.xml": _sheet_xml([[("", "", str(i * 100))]])
        for i in range(1, 12)
    }
    return _xlsx_workbook(sheets, parts=parts)


def _dated_xlsx() -> bytes:
    """One sheet, one date column. Cell style 1 -> numFmtId 14 (m/d/yyyy),
    which is exactly how a real workbook stores a date: a number plus a style.
    """
    styles_xml = (
        f'<styleSheet xmlns="{_S}"><cellXfs count="2">'
        '<xf numFmtId="0"/><xf numFmtId="14" applyNumberFormat="1"/>'
        "</cellXfs></styleSheet>"
    )
    return _xlsx_workbook(
        [("Sales", "sheet1.xml")],
        parts={
            "xl/styles.xml": styles_xml,
            "xl/worksheets/sheet1.xml": _sheet_xml(
                [[("", "", "1618"), ("", "1", "41640")]]
            ),
        },
    )


def _pdf_with_link_annotations() -> bytes:
    """A PDF whose page carries two link annotations, one of them inside a
    FlateDecode object stream (which is where a real producer puts them).
    """
    page_stream = zlib.compress(b"BT /F1 12 Tf 72 720 Td (See the project page.) Tj ET")
    objstm = zlib.compress(
        b"<< /Type /Annot /Subtype /Link /A << /S /URI /URI (https://arxiv.org/abs/1706.03762) >> >>"
    )
    pdf = b"%PDF-1.5\n"
    pdf += b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R /Annots [5 0 R 6 0 R] >>\n"
    pdf += f"<< /Length {len(page_stream)} /Filter /FlateDecode >>\nstream\n".encode("latin-1")
    pdf += page_stream + b"\nendstream\nendobj\n"
    pdf += (
        b"5 0 obj << /Type /Annot /Subtype /Link /A << /S /URI "
        b"/URI (https://www.python.org/dev/peps/pep-0008/) >> >> endobj\n"
    )
    pdf += f"6 0 obj << /Type /ObjStm /Length {len(objstm)} /Filter /FlateDecode >>\nstream\n".encode(
        "latin-1"
    )
    pdf += objstm + b"\nendstream\nendobj\n%%EOF"
    return pdf


# ---------------------------------------------------------------------------
# DOC-42 -- local files
# ---------------------------------------------------------------------------


class _Sdk:
    """The ladder only reaches into ``sdk`` on the network rungs."""


def test_a_local_document_is_readable_by_file_url(tmp_path):
    """DOC-42: "read this PDF on my computer". A local path never touches
    egress, so it can never have worked through the network rungs.
    """
    target = tmp_path / "report.docx"
    target.write_bytes(_docx_with_headings())

    url = target.as_uri()
    result = asyncio.run(FetchLadder().fetch_document(url, sdk=_Sdk()))

    assert result is not None, f"no rung served the local file {url}"
    assert "Chapter One" in (result.markdown or "")
    assert result.provenance.method == "static"
    assert result.metadata.get("local_file") is True


def test_a_local_document_is_readable_by_a_plain_path(tmp_path):
    """DOC-42: users type ``C:\\...\\report.docx``, not ``file:///C:/...``."""
    target = tmp_path / "report.docx"
    target.write_bytes(_docx_with_headings())

    result = asyncio.run(FetchLadder().fetch_document(str(target), sdk=_Sdk()))

    assert result is not None
    assert "Chapter One" in (result.markdown or "")


def test_a_local_read_refuses_a_credential_file(tmp_path):
    """The bound. A local-file rung that reads anything on disk turns a
    ``file://`` href on a hostile page into an exfiltration primitive, so the
    rung serves DOCUMENTS -- not ``.env``, not a private key.
    """
    secret = tmp_path / ".secrets.env"
    secret.write_text("GEMINI_API_KEY=sk-live-not-yours\n", encoding="utf-8")

    result = asyncio.run(FetchLadder().fetch_document(secret.as_uri(), sdk=_Sdk()))

    assert result is None


def test_a_missing_local_path_is_not_served_as_content(tmp_path):
    """Serve nothing rather than garbage: a path that does not exist escalates."""
    missing = tmp_path / "nope.pdf"

    assert asyncio.run(FetchLadder().fetch_document(missing.as_uri(), sdk=_Sdk())) is None


def test_a_unc_path_is_not_a_local_read():
    """``file://server/share/x`` is an SMB fetch wearing a local scheme; serving
    it would route a network read around every egress control the ladder has.
    """
    assert FetchLadder._local_file_path("file://fileserver/share/q3.pdf") is None


def test_a_bare_domain_is_never_mistaken_for_a_path():
    """The ladder also takes bare domains. A relative name must stay a domain
    even when a file of that name happens to sit in the working directory.
    """
    assert FetchLadder._local_file_path("example.com") is None
    assert FetchLadder._local_file_path("reports/q3.pdf") is None
    assert FetchLadder._local_file_path("https://example.com/q3.pdf") is None


def test_an_absolute_path_is_not_turned_into_a_broken_https_url(tmp_path):
    """``sdk`` prefixes a schemeless target with https://, which turned
    ``/home/me/q3.pdf`` into ``https:///home/me/q3.pdf`` -- a URL naming
    nothing, on the exact input the local rung exists to serve.

    ``tmp_path`` is absolute in the RUNNING platform's own terms, which is the
    only definition of "absolute" that matters here: Python 3.13 stopped
    calling ``/home/me`` absolute on Windows (it is drive-relative there) and
    hardcoding one platform's form would test the fixture, not the rule.
    """
    assert names_a_local_file(str(tmp_path / "q3.pdf")) is True
    assert names_a_local_file("example.com") is False
    assert names_a_local_file("https://example.com/q3.pdf") is False


# ---------------------------------------------------------------------------
# DOC-22 / DOC-24 -- docx page count and outline
# ---------------------------------------------------------------------------


def test_docx_reports_its_page_count():
    """DOC-22: page_count was hardcoded None although docProps/app.xml, which
    Word writes, carries <Pages> and the zip is already open.
    """
    result = document_pipeline.convert_document(
        _docx_with_headings(pages=3), DOCX_CT, mode=DependencyMode.BUILTIN
    )

    assert result.page_count == 3
    assert result.structure["page_count"] == 3


def test_a_docx_without_app_xml_says_nothing_about_pages():
    """A DOCX Word never saved has no <Pages>; guessing one would be the worst
    outcome available.
    """
    result = document_pipeline.convert_document(
        _docx_with_headings(pages=None), DOCX_CT, mode=DependencyMode.BUILTIN
    )

    assert result.page_count is None


def test_docx_headings_become_an_outline_and_markdown_headings():
    """DOC-24: w:pStyle was never read, so a heading was indistinguishable from
    body text -- in the outline AND in the served markdown.
    """
    result = document_pipeline.convert_document(
        _docx_with_headings(), DOCX_CT, mode=DependencyMode.BUILTIN
    )

    assert result.structure["outline"] == [
        {"level": 1, "text": "Chapter One"},
        {"level": 2, "text": "Section 1.1"},
    ]
    assert "# Chapter One" in result.markdown
    assert "## Section 1.1" in result.markdown
    # ...and the heading text is still readable prose in .text.
    assert "Chapter One" in result.text


# ---------------------------------------------------------------------------
# DOC-29 / DOC-30 -- sheets
# ---------------------------------------------------------------------------


def test_xlsx_lists_its_sheet_names_and_count():
    """DOC-30: xl/workbook.xml was never opened, so "what tabs are in this
    spreadsheet" had no answer at all.
    """
    result = document_pipeline.convert_document(
        _two_sheet_xlsx(), XLSX_CT, mode=DependencyMode.BUILTIN
    )

    assert result.structure["sheet_names"] == ["Revenue", "Headcount"]
    assert result.structure["sheet_count"] == 2


def test_every_sheet_is_labelled_with_its_own_name():
    """DOC-29: two sheets ran together with no marker, so a value could not be
    attributed to the tab it came from.
    """
    result = document_pipeline.convert_document(
        _two_sheet_xlsx(), XLSX_CT, mode=DependencyMode.BUILTIN
    )

    assert "## Revenue" in result.markdown
    assert "## Headcount" in result.markdown
    assert result.markdown.index("## Revenue") < result.markdown.index("## Headcount")


def test_sheets_come_back_in_workbook_order_not_filename_order():
    """DOC-29's ordering bug: sorting the zip's part names puts sheet10.xml and
    sheet11.xml between sheet1.xml and sheet2.xml, so from ten tabs on the
    workbook was served shuffled.
    """
    result = document_pipeline.convert_document(
        _eleven_sheet_xlsx(), XLSX_CT, mode=DependencyMode.BUILTIN
    )

    assert result.structure["sheet_names"] == [f"Tab{i}" for i in range(1, 12)]
    positions = [result.markdown.index(f"## Tab{i}") for i in range(1, 12)]
    assert positions == sorted(positions), "sheets served out of workbook order"


# ---------------------------------------------------------------------------
# DOC-34 -- date serials
# ---------------------------------------------------------------------------


def test_an_xlsx_date_is_rendered_as_a_date_not_a_serial():
    """DOC-34: a date in XLSX is a NUMBER plus a style. Serving 41640 for
    2014-01-01 is a value nobody asked for and nobody can read.
    """
    result = document_pipeline.convert_document(
        _dated_xlsx(), XLSX_CT, mode=DependencyMode.BUILTIN
    )

    assert "2014-01-01" in result.text
    assert "41640" not in result.text
    # A plain number in an unstyled cell stays a plain number.
    assert "1618" in result.text


@pytest.mark.parametrize("serial", ["-1", "3000000", "notanumber"])
def test_an_out_of_range_serial_is_left_alone(serial):
    """A style says "this is a date"; it does not make the number one. Out of
    the representable range the raw value is served, never a fabricated date.
    """
    styles_xml = (
        f'<styleSheet xmlns="{_S}"><cellXfs count="1">'
        '<xf numFmtId="14" applyNumberFormat="1"/></cellXfs></styleSheet>'
    )
    book = _xlsx_workbook(
        [("Sales", "sheet1.xml")],
        parts={
            "xl/styles.xml": styles_xml,
            "xl/worksheets/sheet1.xml": _sheet_xml([[("", "0", serial)]]),
        },
    )

    result = document_pipeline.convert_document(book, XLSX_CT, mode=DependencyMode.BUILTIN)

    assert serial in result.text


# ---------------------------------------------------------------------------
# DOC-10 -- PDF links
# ---------------------------------------------------------------------------


def test_pdf_link_annotations_become_links():
    """DOC-10: FetchResult.links was hardcoded [] for documents and the parser
    never looked for /URI, so "what does this paper link to" was unanswerable.
    """
    result = document_pipeline.convert_document(
        _pdf_with_link_annotations(), "application/pdf", mode=DependencyMode.BUILTIN
    )

    links = result.structure["links"]
    assert "https://www.python.org/dev/peps/pep-0008/" in links
    assert "https://arxiv.org/abs/1706.03762" in links, "links inside an object stream were missed"


def test_a_documents_links_reach_the_fetch_result():
    """The links have to survive the ladder, which hardcoded ``links=[]``."""
    response = type(
        "_Resp",
        (),
        {
            "body": _pdf_with_link_annotations(),
            "url": "https://example.org/paper.pdf",
            "status_code": 200,
            "truncated": False,
        },
    )()

    result = FetchLadder._document_result(response, "application/pdf")

    assert result is not None
    assert "https://www.python.org/dev/peps/pep-0008/" in result.links
