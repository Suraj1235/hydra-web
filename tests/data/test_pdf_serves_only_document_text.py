r"""REG-DOC15: only what a PAGE draws is the document's text, and legitimate
typography is not garbage.

MEASURED LIVE at the parent commit, on a corpus document -- arXiv 1706.03762
("Attention Is All You Need"):

    served chars: 35574
    font-program mojibake present in SERVED text: True
    at offset 31264
    '...attentions are very sharp for this word.\n14\n\n"@<?F.+>5Dk./s5q\r%
     +>5Gl./s5H/h%nr1ES4+?ht35!C "@<?F.+>5Dk./s5q+>5Gl...'

1,162 characters of ASCII85-armoured binary out of two ``/AIPDFPrivateData3``
streams were served as the tail of the paper. Compressed binary of any kind
eventually contains a ``(...)Tj``-shaped run, and that run is pure printable
ASCII -- so no readability bar can ever catch it. The document itself is the
only thing that knows: a stream is text when a PAGE draws it, and not otherwise.

...and on census p60-280, the OTHER half, measured the same way: 72 correct
strings were DISCARDED, among them

    LOST: 'individuals under the age of 15.\xa0'
    LOST: '  Age, Race, and Hispanic Origin: 2009 to 2022'

because ``str.isprintable()`` is False for every space character except U+0020,
so one NO-BREAK SPACE or EM SPACE put a correct sentence under the 0.99 CMap
printability bar. Font-program mojibake in, real sentences out -- the two
halves of one regression.
"""
from __future__ import annotations

import zlib

from hydra_aci.data import document_pipeline
from hydra_aci.runtime.dependency_mode import DependencyMode

#: A real fragment of the arXiv 1706.03762 stream that was served as text.
REAL_MOJIBAKE = b'"@<?F.+>5Dk./s5q+>5Gl./s5H/h%nr1ES4+?ht35!C'

NBSP = chr(0x00A0)
EM_SPACE = chr(0x2003)


def _obj(num: int, body: bytes) -> bytes:
    return str(num).encode() + b" 0 obj\n" + body + b"\nendobj\n"


def _stream_obj(num: int, body: bytes, extra: bytes = b"") -> bytes:
    return (
        str(num).encode()
        + b" 0 obj\n<< /Length "
        + str(len(body)).encode()
        + extra
        + b" >>\nstream\n"
        + body
        + b"\nendstream\nendobj\n"
    )


def _convert(pdf: bytes) -> str:
    return document_pipeline.convert_document(
        pdf, "application/pdf", mode=DependencyMode.BUILTIN
    ).text


def test_an_embedded_font_program_never_reaches_the_text_path():
    """Half (a), stated at its narrowest. A /FontFile2 stream is a TrueType
    PROGRAM: glyph outlines and tables. Whatever ``(...)Tj``-shaped run its
    compressed bytes happen to contain is not a sentence anyone wrote."""
    font_program = (
        bytes([0x00, 0x01, 0x00, 0x00])
        + bytes([0x00, 0x0C, 0x00, 0x80]) * 4
        + b"(" + REAL_MOJIBAKE + b") Tj "
    )
    page_text = b"BT /F1 12 Tf (Annual report 2024) Tj ET"
    pdf = (
        b"%PDF-1.4\n"
        + _obj(1, b"<< /Type /Page /Parent 2 0 R /Resources 11 0 R /Contents 4 0 R >>")
        + _obj(11, b"<< /Font 10 0 R >>")
        + _obj(10, b"<< /F1 9 0 R >>")
        + _obj(9, b"<< /Type /Font /Subtype /TrueType /FontDescriptor 7 0 R >>")
        + _obj(7, b"<< /Type /FontDescriptor /FontFile2 6 0 R >>")
        + _stream_obj(6, font_program, extra=b" /Length1 " + str(len(font_program)).encode())
        + _stream_obj(4, page_text)
        + b"%%EOF"
    )

    text = _convert(pdf)

    assert "Annual report 2024" in text
    assert REAL_MOJIBAKE.decode("ascii") not in text, repr(text)


def test_a_stream_no_page_draws_is_not_the_documents_text():
    """The general half. ``/AIPDFPrivateData3`` is Adobe Illustrator's private
    data -- not a font, not an image, carrying NO marker in its own dictionary
    that a denylist could name. What settles it is that no page draws it."""
    private_data = b"q " + REAL_MOJIBAKE + b" (" + REAL_MOJIBAKE + b") Tj Q"
    page_text = b"BT /F1 12 Tf (Poverty in the United States: 2022) Tj ET"
    pdf = (
        b"%PDF-1.4\n"
        + _obj(1, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R /PieceInfo 5 0 R >>")
        + _obj(5, b"<< /AIPDFPrivateData3 6 0 R >>")
        + _stream_obj(6, private_data)
        + _stream_obj(4, page_text)
        + b"%%EOF"
    )

    text = _convert(pdf)

    assert "Poverty in the United States: 2022" in text
    assert REAL_MOJIBAKE.decode("ascii") not in text, repr(text)


def test_a_form_xobject_is_page_text():
    """The other side of the same rule, so it cannot be satisfied by serving
    less. A /Subtype /Form XObject IS drawn on the page -- headers, footers,
    stamps and every annotation appearance live in one."""
    page_text = b"BT /F1 12 Tf (Body of the report) Tj ET"
    stamp = b"BT /F1 20 Tf (arXiv:1706.03762v7) Tj ET"
    pdf = (
        b"%PDF-1.4\n"
        + _obj(1, b"<< /Type /Page /Parent 2 0 R /Contents 4 0 R /Resources 11 0 R >>")
        + _obj(11, b"<< /XObject << /X0 6 0 R >> >>")
        + _stream_obj(6, stamp, extra=b" /Type /XObject /Subtype /Form")
        + _stream_obj(4, page_text)
        + b"%%EOF"
    )

    text = _convert(pdf)

    assert "Body of the report" in text
    assert "arXiv:1706.03762v7" in text, repr(text)


def test_a_superseded_page_definition_still_widens_what_counts_as_text():
    """MEASURED on arXiv 1706.03762: its page 1 is defined TWICE -- an original
    inside a compressed /ObjStm naming ``/Contents 101 0 R``, and an incremental
    update at the end of the file naming ``/Contents [ 101 0 R 5956 0 R ]``,
    where 5956 is the "arXiv:...  [cs.CL]" stamp. The index keeps one winner per
    object number and here the /ObjStm copy wins, so a rule that consulted only
    the winner would have dropped 39 characters of REAL text.

    Which definition is current is a question about the xref chain this parser
    does not walk. It does not have to: the set is an ALLOWLIST, so taking every
    definition's /Contents can only ever admit a real content stream."""
    stale_page = b"<< /Type /Page /Contents 4 0 R >>"
    header = b"1 0 "
    objstm = zlib.compress(header + stale_page)
    pdf = (
        b"%PDF-1.4\n"
        b"6 0 obj\n<< /Type /ObjStm /N 1 /First " + str(len(header)).encode()
        + b" /Length " + str(len(objstm)).encode()
        + b" /Filter /FlateDecode >>\nstream\n" + objstm + b"\nendstream\nendobj\n"
        + _stream_obj(4, b"BT /F1 12 Tf (Body of the report) Tj ET")
        + _stream_obj(5, b"BT /F1 12 Tf (arXiv:1706.03762v7) Tj ET")
        # The incremental update: the same object 1, now naming both streams.
        + _obj(1, b"<< /Type /Page /Contents [ 4 0 R 5 0 R ] >>")
        + b"%%EOF"
    )

    text = _convert(pdf)

    assert "Body of the report" in text, repr(text)
    assert "arXiv:1706.03762v7" in text, repr(text)


def test_a_no_break_space_does_not_discard_the_sentence_around_it():
    """Half (b). U+00A0 NO-BREAK SPACE, U+2003 EM SPACE and U+2002 EN SPACE are
    what a typesetter emits, and ``str.isprintable()`` is False for every one of
    them -- so a correct sentence carrying one scored below the 0.99 CMap bar and
    was thrown away. Measured on census p60-280: 72 correct strings lost."""
    # <01>..<06> -> "T", "a", "b", "l", "e", U+00A0 ; <07> -> "1"
    cmap = (
        b"begincmap 1 begincodespacerange\n<00> <FF>\nendcodespacerange\n"
        b"7 beginbfchar\n<01> <0054>\n<02> <0061>\n<03> <0062>\n<04> <006C>\n"
        b"<05> <0065>\n<06> <00A0>\n<07> <0031>\nendbfchar\nendcmap"
    )
    stream = b"BT /F1 12 Tf <01020304050607> Tj ET"
    pdf = (
        b"%PDF-1.4\n"
        + _obj(1, b"<< /Type /Page /Parent 2 0 R /Resources 11 0 R /Contents 4 0 R >>")
        + _obj(11, b"<< /Font 10 0 R >>")
        + _obj(10, b"<< /F1 9 0 R >>")
        + _obj(9, b"<< /Type /Font /ToUnicode 8 0 R >>")
        + _stream_obj(8, cmap)
        + _stream_obj(4, stream)
        + b"%%EOF"
    )

    assert _convert(pdf).strip() == "Table" + NBSP + "1"


def test_the_printability_bar_still_rejects_a_broken_map():
    """The bar is WIDENED to legitimate whitespace, not lowered. C0 and C1
    controls -- what a misattributed CMap actually produces -- are still not
    text, and that is the invariant keeping a wrong letter off the page."""
    c1_garbage = "A" + chr(0x86) + chr(0x87) + chr(0x88)
    c0_garbage = "A" + chr(0x00) + chr(0x01) + chr(0x02)
    assert not document_pipeline._is_cmap_text_readable(c1_garbage)
    assert not document_pipeline._is_cmap_text_readable(c0_garbage)
    # The widening is exactly "space separators plus ASCII whitespace", so a
    # control character never becomes text by riding along with real letters.
    assert document_pipeline._is_cmap_text_readable(EM_SPACE + "Age, Race and Origin")
    assert document_pipeline._is_cmap_text_readable("first line\r\nsecond line")
    assert not document_pipeline._is_cmap_text_readable("ok" + chr(0x85) + chr(0x1C))
