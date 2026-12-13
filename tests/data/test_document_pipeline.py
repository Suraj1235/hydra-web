"""Task 3A: hydra_aci.data.document_pipeline -- binary-document (PDF/DOCX/
XLSX) conversion, core_local baseline + gated Docling/OCR rungs."""
from __future__ import annotations

import io
import zipfile

import pytest

from hydra_aci.data import document_pipeline
from hydra_aci.runtime.dependency_mode import DependencyMode


def _make_simple_pdf(text: str = "Hello World", num_pages: int = 1) -> bytes:
    content_stream = f"BT /F1 24 Tf 100 700 Td ({text}) Tj ET".encode("latin-1")
    page_objs = "".join(
        "<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n" for _ in range(num_pages)
    )
    pdf = b"%PDF-1.4\n"
    pdf += page_objs.encode("latin-1")
    pdf += f"<< /Length {len(content_stream)} >>\nstream\n".encode("latin-1")
    pdf += content_stream + b"\nendstream\nendobj\n%%EOF"
    return pdf


def _make_scanned_pdf(num_pages: int = 1) -> bytes:
    stream_bytes = b"q 100 0 0 100 0 0 cm /Im0 Do Q"
    pdf = b"%PDF-1.4\n"
    pdf += ("<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n" * num_pages).encode("latin-1")
    pdf += f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("latin-1")
    pdf += stream_bytes + b"\nendstream\nendobj\n%%EOF"
    return pdf


def _make_simple_docx(paragraphs=("Hello from docx",)) -> bytes:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f'<w:p xmlns:w="{ns}"><w:r><w:t>{p}</w:t></w:r></w:p>' for p in paragraphs)
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", document_xml)
        zf.writestr("[Content_Types].xml", "<Types/>")
    return buf.getvalue()


def _make_simple_xlsx(strings=("Hello xlsx",)) -> bytes:
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    shared = f'<sst xmlns="{ns}">' + "".join(f"<si><t>{s}</t></si>" for s in strings) + "</sst>"
    sheet = (
        f'<worksheet xmlns="{ns}"><sheetData><row><c t="s"><v>0</v></c></row>'
        "</sheetData></worksheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", shared)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
        zf.writestr("[Content_Types].xml", "<Types/>")
    return buf.getvalue()


def test_core_local_pdf_extraction_works_with_zero_specialized_dependencies():
    pdf_bytes = _make_simple_pdf("Hello World")

    result = document_pipeline.convert_document(pdf_bytes, "application/pdf", mode=DependencyMode.BUILTIN)

    assert "Hello World" in result.text
    assert result.page_count == 1
    assert result.provenance["backend"] == "core_local"
    assert result.provenance["dependency_mode"] == "builtin"
    assert result.structure["ocr_attempted"] is False


def test_docx_core_local_extraction():
    docx_bytes = _make_simple_docx(("Hello from docx", "Second paragraph"))

    result = document_pipeline.convert_document(
        docx_bytes,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        mode=DependencyMode.BUILTIN,
    )

    assert "Hello from docx" in result.text
    assert "Second paragraph" in result.text


def test_xlsx_core_local_extraction():
    xlsx_bytes = _make_simple_xlsx(("Hello xlsx",))

    result = document_pipeline.convert_document(
        xlsx_bytes,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        mode=DependencyMode.BUILTIN,
    )

    assert "Hello xlsx" in result.text


def _make_pdf_with_a_binary_font_stream() -> bytes:
    """A PDF shaped like a real one: a compressed page content stream plus an
    embedded binary stream (a font/CMap) that happens to contain parentheses.
    """
    import zlib

    page_stream = zlib.compress(b"BT /F1 12 Tf 72 720 Td (Annual report 2024) Tj ET")
    # A font/CMap program: binary, and full of incidental parens.
    font_stream = b"\x00\x07\x00B(\x00Z\x00d\x00s)\x00x\x00\x82(\x00\x9c\x00\xa5)\x00\xbd"
    pdf = b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
    pdf += f"<< /Length {len(page_stream)} /Filter /FlateDecode >>\nstream\n".encode("latin-1")
    pdf += page_stream + b"\nendstream\nendobj\n"
    pdf += f"<< /Length {len(font_stream)} /Subtype /CIDFontType0C >>\nstream\n".encode("latin-1")
    pdf += font_stream + b"\nendstream\nendobj\n%%EOF"
    return pdf


def test_pdf_extraction_reads_a_compressed_page_stream():
    result = document_pipeline.convert_document(
        _make_pdf_with_a_binary_font_stream(), "application/pdf", mode=DependencyMode.BUILTIN
    )

    assert "Annual report 2024" in result.text


def test_pdf_extraction_does_not_harvest_binary_font_streams_as_text():
    """MEASURED LIVE on three real PDFs (W3C, IRS fw9, census p60-280): the
    parser pulled every ``(...)`` pair out of EVERY stream, so embedded font
    programs and CMaps came back as the document's text -- 2,276 chars of
    mojibake presented as content. A string is text only when it is the
    operand of a text-showing operator (Tj/TJ/'/").
    """
    result = document_pipeline.convert_document(
        _make_pdf_with_a_binary_font_stream(), "application/pdf", mode=DependencyMode.BUILTIN
    )

    assert "\x00" not in result.text, "raw font bytes leaked into the extracted text"
    assert "\x9c" not in result.text


def test_pdf_extraction_ignores_embedded_javascript():
    """IRS fw9 came back as 56,282 chars of the form's XFA JavaScript -- its
    uncompressed script streams carry parens too, and none of it is the text a
    reader sees."""
    js = b"<< /Length 90 >>\nstream\nvar x = app.viewerType; ADBE.Reader_Value_Asked; f(\"never shown\");\nendstream\nendobj\n"
    pdf = b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n" + js + b"%%EOF"

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert "never shown" not in result.text


def test_pdf_extraction_drops_unreadable_subset_font_strings():
    """MEASURED LIVE on census p60-280: the title extracted perfectly and the
    body came back as 'Xv\\x84Xc\\x8d,ª\\x89ékt\\x93ØU...' -- text shown through a
    SUBSET font, whose byte codes only become letters via a ToUnicode CMap this
    parser does not read. Those bytes are not text in any encoding we have, so
    they are dropped; the readable text beside them is kept.
    """
    import zlib

    stream = zlib.compress(
        b"BT (Poverty in the United States) Tj (Xv\x84Xc\x8d,\xaa\x89\xc3\x93\xd8U) Tj ET"
    )
    pdf = (
        b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        + f"<< /Length {len(stream)} /Filter /FlateDecode >>\nstream\n".encode("latin-1")
        + stream
        + b"\nendstream\nendobj\n%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert "Poverty in the United States" in result.text
    assert "\x84" not in result.text and "\x8d" not in result.text


def _pdf_with_stream(stream: bytes, *, compressed: bool = False) -> bytes:
    import zlib

    body = zlib.compress(stream) if compressed else stream
    flt = b" /Filter /FlateDecode" if compressed else b""
    return (
        b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        + b"<< /Length " + str(len(body)).encode() + flt + b" >>\nstream\n"
        + body
        + b"\nendstream\nendobj\n%%EOF"
    )


def test_pdf_tj_kerning_becomes_the_word_space():
    """MEASURED LIVE on arXiv 1706.03762: text came back as
    'inparticular,havebeen rmlyestablished' -- readable but useless for any
    question about it. A LaTeX PDF encodes the space BETWEEN words as a large
    negative kern inside the TJ array and emits no space character at all, so
    discarding the numbers welds every sentence into one token.
    """
    pdf = _pdf_with_stream(
        b"BT /F1 10 Tf [(Recurrent)-264(neural)-264(netw)10(orks,)-269(long)]TJ ET",
        compressed=True,
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert "Recurrent neural networks, long" in result.text, result.text


def test_pdf_stream_ending_in_a_whitespace_byte_still_decompresses():
    """MEASURED LIVE on the W3C sample: 13,264 real bytes parsed to ZERO chars.
    The stream regex stripped ``\\s*`` before ``endstream``, and deflate output
    ends on an arbitrary byte -- when that byte is 0x0a/0x20 it was eaten, the
    stream no longer inflated, and the whole document came back empty."""
    import zlib

    # Deflate output ends on an arbitrary byte; find a padding length whose
    # compressed form happens to end on a whitespace-valued one.
    for pad in range(2000):
        body = zlib.compress(b"BT (Dummy PDF file) Tj ET" + b"%" * pad)
        if body[-1:] in (b"\n", b"\r", b" ", b"\t"):
            break
    else:  # pragma: no cover - a whitespace terminator always turns up early
        pytest.skip("could not construct a whitespace-terminated deflate stream")
    pdf = (
        b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        b"<< /Length 3 0 R /Filter /FlateDecode >>\nstream\n" + body
        + b"\nendstream\nendobj\n%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert "Dummy PDF file" in result.text


def test_a_truncated_document_yields_the_text_it_did_receive():
    """Egress caps a body at 2 MB, so a large PDF arrives cut in half. Refusing
    to inflate a partial stream turns 'most of the report' into nothing."""
    import zlib

    # Large enough that the first half contains complete deflate blocks -- a
    # 60-byte stream buffers everything and emits nothing, which is a property
    # of deflate, not of the parser.
    filler = " ".join(f"word{i}" for i in range(4000)).encode()
    full = zlib.compress(b"BT (Chapter one begins here) Tj ET " + filler)
    pdf = (
        b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        b"<< /Length 3 0 R /Filter /FlateDecode >>\nstream\n" + full[: len(full) // 2]
        + b"\nendstream\nendobj\n%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert "Chapter one begins here" in result.text


def test_pdf_extraction_decodes_utf16_text_strings():
    """The PDF spec allows a text string to be UTF-16BE, flagged by a BOM.
    Decoded as Latin-1 it arrives NUL-interleaved and is then discarded as
    unreadable -- real text thrown away for want of two bytes of check."""
    shown = b"\xfe\xff" + "Année scolaire".encode("utf-16-be")
    stream = b"BT (" + shown + b") Tj ET"
    pdf = (
        b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        + f"<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
        + stream
        + b"\nendstream\nendobj\n%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert "Année scolaire" in result.text


def test_accented_latin_prose_is_not_mistaken_for_font_codes():
    """The readability guard must not cost real text: accented Latin prose sits
    comfortably above the ASCII bar, and dropping it would be a worse bug than
    the mojibake the guard exists to stop."""
    assert document_pipeline._is_readable("café au lait, s'il vous plaît")
    assert document_pipeline._is_readable("Poverty in the United States: 2022")
    assert not document_pipeline._is_readable("á\x9dÞ®\x8a{I¬ÄÖb\x82Î²¯\x81±éâó\x95Mõ")


def test_pdf_info_dictionary_becomes_document_metadata():
    """"Who wrote this PDF and when" is a question about a document that no
    amount of body text answers. PDFs carry it in the /Info dictionary and
    nothing read it."""
    stream = b"BT (body) Tj ET"
    pdf = (
        b"%PDF-1.4\n"
        b"5 0 obj\n<< /Title (Annual Report 2024) /Author (Treasury) "
        b"/CreationDate (D:20240315120000Z) >>\nendobj\n"
        b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        + f"<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
        + stream
        + b"\nendstream\nendobj\ntrailer\n<< /Info 5 0 R /Root 1 0 R >>\n%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert result.structure.get("title") == "Annual Report 2024"
    assert result.structure.get("author") == "Treasury"


def test_the_documents_own_xmp_wins_over_an_embedded_figures():
    """MEASURED LIVE on census p60-280: fifteen XMP packets, thirteen of them
    titled "Figure 1".."Figure 11" because every embedded figure carries its
    own. Taking the first gives the confident wrong answer "Figure 1", and
    ``pdf:Producer`` does not separate them -- the figures have one too.

    The document decides instead: its title is on its cover page.
    """
    def packet(title: str, author: str) -> bytes:
        return (
            f'<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF><rdf:Description>'
            f"<dc:title><rdf:Alt><rdf:li xml:lang=\"x-default\">{title}</rdf:li></rdf:Alt></dc:title>"
            f"<dc:creator><rdf:Seq><rdf:li>{author}</rdf:li></rdf:Seq></dc:creator>"
            f"<pdf:Producer>Acrobat</pdf:Producer>"
            f"</rdf:Description></rdf:RDF></x:xmpmeta>"
        ).encode()

    stream = b"BT (Poverty in the United States: 2022) Tj (body body) Tj (Figure 1) Tj ET"
    pdf = (
        b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        + packet("Figure 1", "Chart Co")
        + f"<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
        + stream
        + b"\nendstream\nendobj\n"
        + packet("Poverty in the United States: 2022", "U.S. Census Bureau")
        + b"%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert result.structure.get("title") == "Poverty in the United States: 2022"
    assert result.structure.get("author") == "U.S. Census Bureau"


def test_docx_reports_its_own_title_and_author():
    """A .docx keeps the same facts in docProps/core.xml, in a zip already
    open -- there is no reason for documents to answer "who wrote this" only
    when they happen to be PDFs."""
    ns_cp = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
    ns_dc = "http://purl.org/dc/elements/1.1/"
    core = (
        f'<cp:coreProperties xmlns:cp="{ns_cp}" xmlns:dc="{ns_dc}">'
        "<dc:title>Board Minutes</dc:title><dc:creator>A. Clerk</dc:creator>"
        "</cp:coreProperties>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", "<w:document xmlns:w='x'><w:body><w:p><w:r><w:t>hi</w:t></w:r></w:p></w:body></w:document>")
        zf.writestr("docProps/core.xml", core)

    result = document_pipeline.convert_document(
        buf.getvalue(),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        mode=DependencyMode.BUILTIN,
    )

    assert result.structure.get("title") == "Board Minutes"
    assert result.structure.get("author") == "A. Clerk"


def test_an_encrypted_pdf_says_it_is_encrypted():
    """An encrypted PDF's streams do not inflate, so it looked exactly like a
    parser bug: empty output and no reason. Saying so lets a caller do
    something about it."""
    pdf = (
        b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        b"trailer\n<< /Encrypt 9 0 R /Root 1 0 R >>\n%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert result.structure.get("encrypted") is True


def test_an_unencrypted_pdf_is_not_reported_as_encrypted():
    result = document_pipeline.convert_document(
        _make_simple_pdf("plain"), "application/pdf", mode=DependencyMode.BUILTIN
    )

    assert result.structure.get("encrypted") is False


def _make_grid_xlsx() -> bytes:
    """A spreadsheet shaped like a real one: header labels (shared strings)
    beside NUMERIC cells, which carry no ``<t>`` node at all."""
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    shared = (
        f'<sst xmlns="{ns}">'
        "<si><t>Quarter</t></si><si><t>Revenue</t></si><si><t>Q3</t></si>"
        "</sst>"
    )
    sheet = (
        f'<worksheet xmlns="{ns}"><sheetData>'
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>91250.75</v></c></row>'
        "</sheetData></worksheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", shared)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
        zf.writestr("[Content_Types].xml", "<Types/>")
    return buf.getvalue()


def test_xlsx_extraction_keeps_numeric_cells():
    """A spreadsheet's NUMBERS are the reason anyone opens a spreadsheet.

    The parser read only ``sharedStrings.xml`` and inline ``<is><t>`` nodes, so
    every numeric cell -- which stores its value in a bare ``<v>`` with no
    ``<t>`` anywhere -- was silently dropped. The labels came back without the
    figures they label, which is a confident wrong answer rather than a
    failure: "Quarter Revenue Q3" reads like a successful extraction.
    """
    result = document_pipeline.convert_document(
        _make_grid_xlsx(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        mode=DependencyMode.BUILTIN,
    )

    assert "91250.75" in result.text, "the numeric cell was dropped"
    assert "Revenue" in result.text


def test_xlsx_extraction_keeps_each_row_on_its_own_line():
    """Values joined into one blob lose the label/value adjacency that makes a
    grid answerable -- "revenue for Q3" needs Q3 and 91250.75 on one row."""
    result = document_pipeline.convert_document(
        _make_grid_xlsx(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        mode=DependencyMode.BUILTIN,
    )

    rows = [line for line in result.text.splitlines() if line.strip()]
    assert len(rows) == 2, f"expected one line per sheet row, got {rows!r}"
    assert "Q3" in rows[1] and "91250.75" in rows[1]


def test_xlsx_extraction_does_not_dump_unused_shared_strings():
    """The shared-string table is a workbook-wide DICTIONARY, not content: it
    was appended wholesale, so strings belonging to no cell on any sheet still
    appeared in the extracted text."""
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    shared = f'<sst xmlns="{ns}"><si><t>Used</t></si><si><t>NEVER-REFERENCED</t></si></sst>'
    sheet = (
        f'<worksheet xmlns="{ns}"><sheetData>'
        '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
        "</sheetData></worksheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/sharedStrings.xml", shared)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
        zf.writestr("[Content_Types].xml", "<Types/>")

    result = document_pipeline.convert_document(
        buf.getvalue(),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        mode=DependencyMode.BUILTIN,
    )

    assert "Used" in result.text
    assert "NEVER-REFERENCED" not in result.text


def test_docling_rung_is_not_activated_in_builtin_mode_even_if_installed(monkeypatch):
    class _FakeActiveDoclingWorker:
        adapter_state = "active"

        def health_probe(self) -> bool:
            return True

        def execute(self, *args, **kwargs):
            raise AssertionError("docling must never execute while DependencyMode is BUILTIN")

    def fake_worker_for(name, mode):
        if name == "docling" and mode is DependencyMode.AUGMENTED:
            return _FakeActiveDoclingWorker()
        return None

    monkeypatch.setattr(document_pipeline.upstreams, "worker_for", fake_worker_for)

    pdf_bytes = _make_simple_pdf("Hello World")
    result = document_pipeline.convert_document(pdf_bytes, "application/pdf", mode=DependencyMode.BUILTIN)

    assert result.provenance["backend"] == "core_local"
    assert "Hello World" in result.text


def test_ocr_subrung_never_invoked_for_real_embedded_text():
    pdf_bytes = _make_simple_pdf("A page with plenty of real embedded text content right here")

    result = document_pipeline.convert_document(pdf_bytes, "application/pdf", mode=DependencyMode.BUILTIN)

    assert result.structure["low_text_density"] is False
    assert result.structure["ocr_attempted"] is False
    assert result.structure["ocr_reason"] == "not_needed"


def test_ocr_subrung_reports_truthful_unavailable_for_scanned_page_never_crashes():
    scanned_bytes = _make_scanned_pdf(num_pages=1)

    result = document_pipeline.convert_document(scanned_bytes, "application/pdf", mode=DependencyMode.BUILTIN)

    assert result.structure["low_text_density"] is True
    assert result.structure["ocr_attempted"] is False
    assert result.structure["ocr_unavailable"] is True
    assert result.structure["ocr_reason"] == "ocr_unavailable"


def test_unsupported_document_type_raises_typed_error():
    with pytest.raises(document_pipeline.UnsupportedDocumentType):
        document_pipeline.convert_document(b"not a document", "text/plain", mode=DependencyMode.BUILTIN)


def test_document_pipeline_never_fetches_a_url_itself():
    import inspect

    source = inspect.getsource(document_pipeline)
    for banned in ("httpx", "urllib.request", "requests."):
        assert banned not in source


def test_augmented_docling_result_is_used_with_truthful_provenance(monkeypatch):
    class _DoclingWorker:
        adapter_state = "active"

        def health_probe(self):
            return True

        def execute(self, content, content_type):
            assert content.startswith(b"%PDF-")
            assert content_type == "application/pdf"
            return {
                "text": "Docling text",
                "markdown": "# Docling text",
                "page_count": 1,
                "low_text_density": False,
            }

    monkeypatch.setattr(
        document_pipeline.upstreams,
        "worker_for",
        lambda name, mode: _DoclingWorker()
        if name == "docling" and mode is DependencyMode.AUGMENTED
        else None,
    )
    monkeypatch.setattr(
        document_pipeline.upstreams,
        "execute_bounded",
        lambda worker, *args, **kwargs: worker.execute(*args),
    )

    result = document_pipeline.convert_document(
        _make_simple_pdf("ignored core text"),
        "application/pdf",
        mode=DependencyMode.AUGMENTED,
    )

    assert result.text == "Docling text"
    assert result.markdown == "# Docling text"
    assert result.provenance["backend"] == "docling"
    assert result.provenance["docling_state"] == "used"
    assert result.provenance["fallback_reason"] is None


def test_docling_failure_falls_back_to_core_with_typed_reason(monkeypatch):
    class _DoclingWorker:
        adapter_state = "active"

        def health_probe(self):
            return True

    monkeypatch.setattr(
        document_pipeline.upstreams,
        "worker_for",
        lambda name, mode: _DoclingWorker() if name == "docling" else None,
    )

    def _fail(*args, **kwargs):
        raise RuntimeError("private upstream detail")

    monkeypatch.setattr(document_pipeline.upstreams, "execute_bounded", _fail)

    result = document_pipeline.convert_document(
        _make_simple_pdf("Core survives"),
        "application/pdf",
        mode=DependencyMode.AUGMENTED,
    )

    assert "Core survives" in result.text
    assert result.provenance["backend"] == "core_local"
    assert result.provenance["docling_state"] == "failed"
    assert result.provenance["fallback_reason"] == "docling_failed:RuntimeError"
    assert "private upstream detail" not in str(result.provenance)


def test_low_density_document_uses_available_paddleocr_text(monkeypatch):
    class _PaddleWorker:
        adapter_state = "active"

        def health_probe(self):
            return True

        def execute(self, content, content_type):
            assert content.startswith(b"%PDF-")
            return {
                "text": "Text recovered by OCR",
                "markdown": "Text recovered by OCR",
                "page_count": 1,
                "low_text_density": False,
            }

    def _worker_for(name, mode):
        if name == "paddleocr" and mode is DependencyMode.AUGMENTED:
            return _PaddleWorker()
        return None

    monkeypatch.setattr(document_pipeline.upstreams, "worker_for", _worker_for)
    monkeypatch.setattr(
        document_pipeline.upstreams,
        "execute_bounded",
        lambda worker, *args, **kwargs: worker.execute(*args),
    )

    result = document_pipeline.convert_document(
        _make_scanned_pdf(),
        "application/pdf",
        mode=DependencyMode.AUGMENTED,
    )

    assert result.text == "Text recovered by OCR"
    assert result.structure["ocr_attempted"] is True
    assert result.structure["ocr_unavailable"] is False
    assert result.structure["ocr_reason"] == "used"
    assert result.provenance["backend"] == "paddleocr"
