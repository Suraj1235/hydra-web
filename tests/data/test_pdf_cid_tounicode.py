"""DOC-15: text shown through a SUBSET font becomes letters via /ToUnicode.

MEASURED CEILING (before this capability existed): the W3C sample PDF at
``https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf``
is 13,264 real bytes whose content stream inflates to ``<01020303> Tj``,
``<04> Tj`` ... -- hex GLYPH INDICES into a subset of Arial-BoldMT. The
parser extracted ZERO characters from it and the ladder declined the fetch.
Those codes only become "Dummy PDF file" through the font's /ToUnicode CMap.

The fixture is that exact file, byte for byte (sha256
3df79d34abbca99308e79cb94461c1893582604d68329a41fd4bec1885e6adb4), vendored
so the gate does not depend on w3.org being up. A synthesised CID PDF is not
evidence here: three real PDFs returned mojibake while synthesised fixtures
passed, which is why the council required a real downloaded document.
"""
from __future__ import annotations

import zlib
from pathlib import Path

from hydra_aci.data import document_pipeline
from hydra_aci.data.fetch_ladder import FetchLadder
from hydra_aci.runtime.dependency_mode import DependencyMode

FIXTURES = Path(__file__).resolve().parent / "fixtures"
W3C_DUMMY = FIXTURES / "w3c_dummy_cid.pdf"


def _printable_ratio(text: str) -> float:
    return sum(1 for ch in text if ch.isprintable() or ch in " \t\n") / max(1, len(text))


def test_cid_cmap_pdf_yields_real_text():
    """The whole item, on the real document that measured the ceiling."""
    content = W3C_DUMMY.read_bytes()
    assert len(content) == 13264, "fixture is not the measured file"

    result = document_pipeline.convert_document(
        content, "application/pdf", mode=DependencyMode.BUILTIN
    )

    assert "Dummy PDF file" in result.text, repr(result.text)
    assert _printable_ratio(result.text) > 0.99


def test_the_ladder_now_serves_the_document_it_declined():
    """The parser gain has to survive the serving boundary, which is where the
    printable-ratio guard drops mojibake. Before this, `_document_result`
    returned None for this file because the extraction was empty."""

    class _Response:
        body = W3C_DUMMY.read_bytes()
        url = "https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf"
        status_code = 200
        truncated = False
        ua_escalated = False

    result = FetchLadder._document_result(_Response(), "application/pdf")

    assert result is not None
    assert "Dummy PDF file" in result.markdown


def test_unparseable_format_serves_nothing():
    """The mission-critical half. A legacy .doc (OLE2 compound file) has no
    parser here, and the honest answer is to escalate -- NOT to hand back
    whatever ASCII happens to sit in the container. Silent wrongness is the
    worst outcome available."""

    class _Response:
        # A real OLE2 header plus the kind of incidental ASCII a .doc carries.
        body = (
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 40
            + b"Root Entry\x00W\x00o\x00r\x00d\x00D\x00o\x00c\x00u\x00m\x00e\x00n\x00t\x00"
            + b"\x00" * 200
        )
        url = "https://example.com/legacy.doc"
        status_code = 200
        truncated = False
        ua_escalated = False

    assert FetchLadder._document_result(_Response(), "application/msword") is None


def test_a_glyph_the_cmap_does_not_name_is_not_silently_dropped():
    """Coverage is all-or-nothing per shown string. Dropping just the unmapped
    code turns "Dummy" into "Dumy" -- a confidently wrong reading of the
    document, which is worse than not reading it. The string with a complete
    map is still served."""
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
        b"1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        b"3 beginbfchar\n<01> <0044>\n<02> <0075>\n<03> <006D>\nendbfchar\n"
        b"endcmap CMapName currentdict /CMap defineresource pop end end"
    )
    # <01020303> is fully mapped -> "Dumm"; <0109> uses code 09, which the CMap
    # does not name.
    stream = b"BT /F1 12 Tf <01020303> Tj <0109> Tj ET"
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Page /Parent 2 0 R /Resources 11 0 R /Contents 4 0 R >>\nendobj\n"
        b"11 0 obj\n<< /Font 10 0 R >>\nendobj\n"
        b"10 0 obj\n<< /F1 9 0 R >>\nendobj\n"
        b"9 0 obj\n<< /Type /Font /Subtype /TrueType /ToUnicode 8 0 R >>\nendobj\n"
        b"8 0 obj\n<< /Length " + str(len(cmap)).encode() + b" >>\nstream\n" + cmap
        + b"\nendstream\nendobj\n"
        b"4 0 obj\n<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream
        + b"\nendstream\nendobj\n%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert "Dumm" in result.text
    assert "Dum\t" not in result.text
    # The half-known string contributed nothing at all rather than "D".
    assert result.text.strip() == "Dumm"


def test_two_fonts_disagreeing_on_a_code_do_not_produce_a_wrong_letter():
    """A document-wide merged map is only safe where the fonts AGREE. Two
    subset fonts routinely assign different letters to code <01>; a merged map
    would serve one of them for both. Where the page's /Resources say which
    font is active, each string is decoded through ITS OWN map."""
    cmap_a = (
        b"begincmap 1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        b"1 beginbfchar\n<01> <0041>\nendbfchar\nendcmap"
    )
    cmap_b = (
        b"begincmap 1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        b"1 beginbfchar\n<01> <005A>\nendbfchar\nendcmap"
    )
    stream = b"BT /F1 12 Tf <01> Tj /F2 12 Tf <01> Tj ET"

    def obj(num: int, body: bytes) -> bytes:
        return str(num).encode() + b" 0 obj\n" + body + b"\nendobj\n"

    def stream_obj(num: int, body: bytes) -> bytes:
        return (
            str(num).encode() + b" 0 obj\n<< /Length " + str(len(body)).encode()
            + b" >>\nstream\n" + body + b"\nendstream\nendobj\n"
        )

    pdf = (
        b"%PDF-1.4\n"
        + obj(1, b"<< /Type /Page /Parent 2 0 R /Resources 11 0 R /Contents 4 0 R >>")
        + obj(11, b"<< /Font 10 0 R >>")
        + obj(10, b"<< /F1 9 0 R /F2 19 0 R >>")
        + obj(9, b"<< /Type /Font /ToUnicode 8 0 R >>")
        + obj(19, b"<< /Type /Font /ToUnicode 18 0 R >>")
        + stream_obj(8, cmap_a)
        + stream_obj(18, cmap_b)
        + stream_obj(4, stream)
        + b"%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert "A" in result.text and "Z" in result.text


def test_a_cmap_inside_a_compressed_object_stream_is_still_found():
    """MEASURED on the corpus: arXiv 1706.03762 keeps all 23 of its /ToUnicode
    maps inside compressed /ObjStm objects, and census p60-280 keeps 9 there.
    A parser that only reads plain objects finds NONE of them -- which is every
    professionally produced PDF."""
    cmap = (
        b"begincmap 1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        b"2 beginbfchar\n<01> <0048>\n<02> <0069>\nendbfchar\nendcmap"
    )
    stream = b"BT /F1 12 Tf <0102> Tj ET"
    # Objects 1 (page), 11 (resources), 10 (font dict), 9 (font) live inside an
    # object stream, exactly as a real producer writes them.
    parts = [
        (1, b"<< /Type /Page /Parent 2 0 R /Resources 11 0 R /Contents 4 0 R >>"),
        (11, b"<< /Font 10 0 R >>"),
        (10, b"<< /F1 9 0 R >>"),
        (9, b"<< /Type /Font /ToUnicode 8 0 R >>"),
    ]
    bodies = b""
    header = b""
    for num, body in parts:
        header += str(num).encode() + b" " + str(len(bodies)).encode() + b" "
        bodies += body + b" "
    objstm = zlib.compress(header + bodies)
    pdf = (
        b"%PDF-1.4\n"
        b"6 0 obj\n<< /Type /ObjStm /N 4 /First " + str(len(header)).encode()
        + b" /Length " + str(len(objstm)).encode() + b" /Filter /FlateDecode >>\nstream\n"
        + objstm + b"\nendstream\nendobj\n"
        b"8 0 obj\n<< /Length " + str(len(cmap)).encode() + b" >>\nstream\n" + cmap
        + b"\nendstream\nendobj\n"
        b"4 0 obj\n<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream
        + b"\nendstream\nendobj\n%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert "Hi" in result.text


def test_cmap_decoded_text_is_held_to_a_stricter_printable_bar():
    """REGRESSION RISK, inverted: a new decoder returning ~85%-printable
    near-garbage PASSES the 0.8 serving guard and becomes a wrong answer. Text
    that came through a CMap is the producer's own declaration of what the
    glyphs mean, so it should be essentially 100% printable -- anything less is
    a broken map, and a broken map serves nothing."""
    cmap = (
        b"begincmap 1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        b"4 beginbfchar\n<01> <0041>\n<02> <0086>\n<03> <0087>\n<04> <0088>\nendbfchar\nendcmap"
    )
    stream = b"BT /F1 12 Tf <01020304> Tj ET"

    def stream_obj(num: int, body: bytes) -> bytes:
        return (
            str(num).encode() + b" 0 obj\n<< /Length " + str(len(body)).encode()
            + b" >>\nstream\n" + body + b"\nendstream\nendobj\n"
        )

    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Page /Parent 2 0 R /Resources 11 0 R /Contents 4 0 R >>\nendobj\n"
        b"11 0 obj\n<< /Font 10 0 R >>\nendobj\n"
        b"10 0 obj\n<< /F1 9 0 R >>\nendobj\n"
        b"9 0 obj\n<< /Type /Font /ToUnicode 8 0 R >>\nendobj\n"
        + stream_obj(8, cmap)
        + stream_obj(4, stream)
        + b"%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    # 1 of 4 characters printable -- a map this broken serves nothing.
    assert result.text.strip() == ""


def test_a_cjk_cmap_is_not_rejected_for_being_unascii():
    """The ASCII-density half of `_is_readable` states what the OLD parser
    could decode: without a CMap, a mostly-high-byte string IS font codes. A
    string decoded THROUGH the producer's own map has different provenance, and
    holding it to an ASCII bar would make every CJK document unreadable by
    construction -- a carve-out the mission forbids."""
    cmap = (
        b"begincmap 1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
        b"1 beginbfrange\n<0001> <0003> <4E2D>\nendbfrange\nendcmap"
    )
    stream = b"BT /F1 12 Tf <000100020003> Tj ET"

    def stream_obj(num: int, body: bytes) -> bytes:
        return (
            str(num).encode() + b" 0 obj\n<< /Length " + str(len(body)).encode()
            + b" >>\nstream\n" + body + b"\nendstream\nendobj\n"
        )

    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Page /Parent 2 0 R /Resources 11 0 R /Contents 4 0 R >>\nendobj\n"
        b"11 0 obj\n<< /Font 10 0 R >>\nendobj\n"
        b"10 0 obj\n<< /F1 9 0 R >>\nendobj\n"
        b"9 0 obj\n<< /Type /Font /ToUnicode 8 0 R >>\nendobj\n"
        + stream_obj(8, cmap)
        + stream_obj(4, stream)
        + b"%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert result.text.strip() == "中丮丯"


def test_a_pdf_without_any_cmap_reads_exactly_as_before():
    """The no-regression invariant, stated as a test: a document whose fonts
    carry no /ToUnicode goes down the unchanged latin-1 path."""
    stream = b"BT /F1 12 Tf (Annual report 2024) Tj ET"
    pdf = (
        b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        + b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream
        + b"\nendstream\nendobj\n%%EOF"
    )

    result = document_pipeline.convert_document(pdf, "application/pdf", mode=DependencyMode.BUILTIN)

    assert "Annual report 2024" in result.text
    assert result.structure.get("cmap_fonts") is None
