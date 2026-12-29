"""C-DOCS-2 / Ruling 6 (P2, "ZIP+XML container formats") -- the second half of
the format-coverage cluster, every test against a REAL downloaded document.

Ruling 6's failing-test clause is explicit that a synthesised fixture is not
evidence here ("three real PDFs returned mojibake while fixtures passed"), so
each fixture below is the exact bytes a live URL served, recorded in
``FIXTURE_SOURCES``. The live re-fetch of those same URLs is the acceptance
axis in ``scratchpad/live_guard.py``.

Census ids and the user ask each one answers:

* DOC-07 -- "what values were filled into this PDF's form fields?"
* DOC-11 -- "was this PDF digitally signed?"
* DOC-25 -- "what tracked changes / comments are on this docx?"
* DOC-26 -- "get the images embedded in a docx"
* DOC-31 -- "give me a formula cell's computed value"
* DOC-37 -- "read a PowerPoint (.pptx)"
* DOC-38 -- "read an OpenDocument (.odt/.ods) file"
"""
from __future__ import annotations

import pathlib

import pytest

from hydra_aci.data import document_pipeline
from hydra_aci.runtime.dependency_mode import DependencyMode

FIXTURES = pathlib.Path(__file__).parent / "fixtures"

#: Every fixture is a byte-for-byte copy of what these URLs served. Recorded
#: here so the fixture can be re-derived, and so the live axis and the unit
#: tests are provably reading the SAME document.
FIXTURE_SOURCES = {
    "poi_delins.docx":
        "https://raw.githubusercontent.com/apache/poi/trunk/test-data/document/delins.docx",
    "poi_comment.docx":
        "https://raw.githubusercontent.com/apache/poi/trunk/test-data/document/comment.docx",
    "poi_various_pictures.docx":
        "https://raw.githubusercontent.com/apache/poi/trunk/test-data/document/VariousPictures.docx",
    "poi_sample_show.pptx":
        "https://raw.githubusercontent.com/apache/poi/trunk/test-data/slideshow/SampleShow.pptx",
    "poi_sample.xlsx":
        "https://raw.githubusercontent.com/apache/poi/trunk/test-data/spreadsheet/sample.xlsx",
    "lo_example.odt":
        "https://raw.githubusercontent.com/LibreOffice/core/master/android/default-document/example.odt",
    "lo_example_test.ods":
        "https://raw.githubusercontent.com/LibreOffice/core/master/android/default-document/example_test.ods",
    "opm_sf144.pdf": "https://www.opm.gov/forms/pdf_fill/sf144.pdf",
    "govinfo_signed_cfr.pdf":
        "https://www.govinfo.gov/content/pkg/CFR-2023-title17-vol4/pdf/"
        "CFR-2023-title17-vol4-sec240-10b5-1.pdf",
}

DOCX_CT = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_CT = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX_CT = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
ODT_CT = "application/vnd.oasis.opendocument.text"
ODS_CT = "application/vnd.oasis.opendocument.spreadsheet"


def _fixture(name: str) -> bytes:
    path = FIXTURES / name
    if not path.exists():  # pragma: no cover - fixture is committed
        pytest.fail(f"missing fixture {name} (source: {FIXTURE_SOURCES.get(name)})")
    return path.read_bytes()


def _convert(name: str, content_type: str):
    return document_pipeline.convert_document(
        _fixture(name), content_type, mode=DependencyMode.BUILTIN
    )


def test_fixture_sources_are_all_recorded():
    """A fixture nobody can re-derive is a fixture nobody can re-verify."""
    on_disk = {p.name for p in FIXTURES.iterdir() if p.is_file()}
    for name in FIXTURE_SOURCES:
        assert name in on_disk, f"{name} is documented but not committed"


# ---------------------------------------------------------------------------
# DOC-07 -- PDF form field values
# ---------------------------------------------------------------------------


def test_pdf_acroform_field_values_are_readable():
    """DOC-07: a filled field's value lives in the field dict's ``/V``, which no
    content stream ever renders -- so before this it was unreachable text.

    SF-144's ``Print``/``Clear``/``Save`` fields carry real ``/V`` values and its
    44 fields carry real ``/T`` names; every one of them sat inside a compressed
    /ObjStm, which is why a plain-object scan of this file finds ``/FT`` zero
    times.
    """
    result = _convert("opm_sf144.pdf", "application/pdf")

    fields = result.structure["form_fields"]
    assert result.structure["form_field_count"] == 44
    by_name = {field["name"]: field for field in fields}
    assert by_name["name"]["label"] == "Name (Last, First, Middle Initial)"
    assert by_name["name"]["type"] == "text"
    assert by_name["Print"]["value"] == "Print Form"
    assert by_name["yes8"]["type"] == "button"
    # Filled values are the ANSWER to DOC-07, so they must reach the text a
    # reader actually gets -- structure alone is a side channel.
    assert "Print Form" in result.markdown


def test_an_unfilled_field_is_reported_empty_not_invented():
    """SF-144 ships blank: ``/V()`` on most fields and no ``/V`` at all on the
    rest. Both mean "nothing was filled in", and neither may become a value.
    """
    result = _convert("opm_sf144.pdf", "application/pdf")

    by_name = {field["name"]: field for field in result.structure["form_fields"]}
    assert by_name["dob"]["value"] is None
    assert by_name["bransh"]["value"] == ""
    assert result.structure["filled_form_field_count"] == 3


def test_a_pdf_with_no_form_says_so_rather_than_nothing():
    """"Does this PDF have a form" must be answerable NO, not unanswerable."""
    result = _convert("govinfo_signed_cfr.pdf", "application/pdf")

    assert result.structure["form_field_count"] == 0
    assert result.structure["form_fields"] == []


# ---------------------------------------------------------------------------
# DOC-11 -- PDF signature presence
# ---------------------------------------------------------------------------


def test_a_signed_pdf_reports_its_signature_and_signer():
    """DOC-11: the GPO signs every govinfo PDF -- ``/Type/Sig`` with
    ``/SubFilter/adbe.pkcs7.detached``, a ``USGPOSignature`` field and
    ``/Name(Government Publishing Office)``.
    """
    result = _convert("govinfo_signed_cfr.pdf", "application/pdf")

    assert result.structure["signature_present"] is True
    signatures = result.structure["signatures"]
    assert len(signatures) == 1
    assert signatures[0]["signer"] == "Government Publishing Office"
    assert signatures[0]["sub_filter"] == "adbe.pkcs7.detached"
    assert signatures[0]["field"] == "USGPOSignature"
    # A parser that cannot check the certificate chain must never let anyone
    # read "signed" as "verified". THIS is the DOC-11 silent-wrongness risk.
    assert signatures[0]["verified"] is False
    assert result.structure["signature_verification"] == "not_attempted"


def test_a_usage_rights_signature_is_not_reported_as_signing_the_document():
    """SF-144 carries ``/Perms/UR3<</ByteRange[...]>>`` -- Adobe's Reader-
    extensions signature. It IS a signature object, and reporting it as "this
    document was signed" would answer "who signed it?" with the form designer.
    Presence of ``/ByteRange`` alone is therefore not the test.
    """
    result = _convert("opm_sf144.pdf", "application/pdf")

    assert result.structure["signature_present"] is False
    assert result.structure["signatures"] == []
    assert result.structure["usage_rights_signature"] is True


# ---------------------------------------------------------------------------
# DOC-25 -- docx tracked changes and comments
# ---------------------------------------------------------------------------


def test_docx_tracked_insertions_and_deletions_are_reported():
    """DOC-25: ``w:ins``/``w:del`` were never referenced, so a document under
    review read exactly like a clean one.
    """
    result = _convert("poi_delins.docx", DOCX_CT)

    changes = result.structure["tracked_changes"]
    assert result.structure["tracked_change_count"] == len(changes)
    kinds = {change["kind"] for change in changes}
    assert kinds == {"insertion", "deletion"}
    assert {change["author"] for change in changes} == {"pavel"}
    deletions = [c for c in changes if c["kind"] == "deletion" and c["text"]]
    assert any("Maang Tika" in c["text"] for c in deletions), deletions
    assert any(c["date"].startswith("2009-07-24") for c in changes)


def test_deleted_text_never_enters_the_body_it_was_deleted_from():
    """``w:delText`` is text the author REMOVED. Serving it as body prose is a
    wrong answer wearing a document's authority, so it belongs in the tracked-
    change record and nowhere else.
    """
    result = _convert("poi_delins.docx", DOCX_CT)

    assert "Maang Tika" not in result.text
    assert "Maang Tika" not in result.markdown


def test_docx_comments_are_reported_with_author_and_text():
    """DOC-25's other half: ``word/comments.xml``."""
    result = _convert("poi_comment.docx", DOCX_CT)

    comments = result.structure["comments"]
    assert result.structure["comment_count"] == 1
    assert comments[0]["author"] == "Unbekannter Autor"
    assert "This is the first line" in comments[0]["text"]
    assert "This is the second line" in comments[0]["text"]
    assert comments[0]["date"].startswith("2019-10-11")
    # MEASURED LIVE: this document's w:body is EMPTY -- the comment is all it
    # holds -- and the ladder declines an empty extraction, so before the
    # comment reached the markdown the whole file was simply unreadable.
    assert "Unbekannter Autor" in result.markdown
    assert "This is the first line" in result.markdown


def test_a_comment_is_marked_as_a_comment_and_not_spliced_into_the_prose():
    """A reviewer's remark inlined into body text becomes a sentence nobody
    wrote, and is then quotable as the document's own claim.
    """
    result = _convert("poi_comment.docx", DOCX_CT)

    assert "## Comments" in result.markdown
    # result.text is the DOCUMENT. The appendix lives in the rendering.
    assert "This is the first line" not in result.text


def test_tracked_changes_are_summarised_in_the_text_not_inlined():
    """36 changes inlined would push the document out of any capped rendering,
    and the deleted text would be back in the prose it was deleted from.
    """
    result = _convert("poi_delins.docx", DOCX_CT)

    assert "## Tracked changes" in result.markdown
    assert "by pavel" in result.markdown
    assert "Maang Tika" not in result.markdown


def test_a_clean_docx_reports_no_tracked_changes_rather_than_omitting_them():
    result = _convert("poi_various_pictures.docx", DOCX_CT)

    assert result.structure["tracked_change_count"] == 0
    assert result.structure["comment_count"] == 0


# ---------------------------------------------------------------------------
# DOC-26 -- docx embedded images
# ---------------------------------------------------------------------------


def test_docx_embedded_images_are_enumerated_with_type_size_and_alt_text():
    """DOC-26: ``word/media/*`` was never touched, so "what pictures are in this
    document" had no answer at all -- not even "five".
    """
    result = _convert("poi_various_pictures.docx", DOCX_CT)

    images = result.structure["images"]
    assert result.structure["image_count"] == 5
    by_part = {image["part"]: image for image in images}
    assert set(by_part) == {
        "word/media/image1.wmf",
        "word/media/image2.png",
        "word/media/image3.emf",
        "word/media/image4.emf",
        "word/media/image5.jpeg",
    }
    assert by_part["word/media/image2.png"]["content_type"] == "image/png"
    assert by_part["word/media/image2.png"]["bytes"] == 3043
    # The alt text is the only thing in the file that says what a picture IS.
    assert sorted(image["description"] for image in images if image["description"]) == [
        "clock.jpg", "cow.pict", "santa.wmf", "tomcat.png", "wrench.emf",
    ]


def test_a_docx_with_no_images_reports_zero():
    result = _convert("poi_comment.docx", DOCX_CT)

    assert result.structure["image_count"] == 0
    assert result.structure["images"] == []


# ---------------------------------------------------------------------------
# DOC-31 -- xlsx formula values
# ---------------------------------------------------------------------------


def test_a_cached_formula_value_is_served_as_the_cells_value():
    """``<c r="B10"><f>SUM(B1:B9)</f><v>4995</v></c>`` -- Excel caches what the
    formula evaluated to, and THAT is the answer to "what does B10 say".
    """
    result = _convert("poi_sample.xlsx", XLSX_CT)

    assert "4995" in result.text
    assert result.structure["formula_cell_count"] == 1
    assert result.structure["uncached_formula_cell_count"] == 0


def test_an_uncached_formula_shows_the_formula_instead_of_vanishing(tmp_path):
    """DOC-31, the measured half: a writer that never evaluates (openpyxl, POI,
    and every other library that just writes ``<f>``) caches no ``<v>``, and the
    cell silently became an EMPTY STRING -- so a Total row lost its total and
    the row it sat in still looked complete.

    There is no computed value to serve and inventing one is the worst outcome
    available, so the cell serves the formula it holds, and the count of such
    cells is disclosed.
    """
    workbook = _xlsx_with_uncached_formula()
    result = document_pipeline.convert_document(
        workbook, XLSX_CT, mode=DependencyMode.BUILTIN
    )

    assert "=SUM(B1:B2)" in result.text, result.text
    assert result.structure["uncached_formula_cell_count"] == 1
    assert result.structure["formula_cell_count"] == 1


def _xlsx_with_uncached_formula() -> bytes:
    """The exact shape openpyxl writes: ``<f>`` with no ``<v>`` sibling.

    Built by editing the REAL ``sample.xlsx`` -- the ``<v>`` is removed from the
    workbook whose cached form the test above proves works, so the two tests
    differ in exactly the one byte-range under test and nothing else.
    """
    import io
    import zipfile

    source = _fixture("poi_sample.xlsx")
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(source)) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            blob = src.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                assert b"<f>SUM(B1:B9)</f><v>4995</v>" in blob, blob[:200]
                blob = blob.replace(
                    b"<f>SUM(B1:B9)</f><v>4995</v>", b"<f>SUM(B1:B2)</f>"
                )
            dst.writestr(item, blob)
    return out.getvalue()


# ---------------------------------------------------------------------------
# DOC-37 -- .pptx
# ---------------------------------------------------------------------------


def test_pptx_slides_are_read_in_presentation_order():
    """DOC-37: the PK sniff only ever tried DOCX then XLSX, so a real deck
    raised ``UnsupportedDocumentType`` and the ladder escalated to a browser
    that cannot read a .pptx either.
    """
    result = _convert("poi_sample_show.pptx", PPTX_CT)

    assert result.structure["slide_count"] == 2
    assert result.page_count == 2
    assert "Title of the first slide" in result.text
    assert "This is the second slide" in result.text
    # p:sldIdLst is the ONLY statement of slide order; part names are arbitrary.
    assert result.text.index("Title of the first slide") < result.text.index(
        "This is the second slide"
    )
    assert result.structure["title"] == "SlideShow Sample"


def test_pptx_speaker_notes_are_attributed_to_their_slide():
    """Notes are what the deck does not say out loud; merging them into the
    slide body would attribute a note to the slide as though projected.
    """
    result = _convert("poi_sample_show.pptx", PPTX_CT)

    assert "I am the notes of the first slide" in result.markdown
    notes = result.structure["slide_notes"]
    assert notes["1"].startswith("I am the notes of the first slide")


def test_a_pptx_is_recognised_from_its_bytes_with_a_lying_content_type():
    """Servers mislabel; the PK sniff is the mechanism that survives that."""
    result = document_pipeline.convert_document(
        _fixture("poi_sample_show.pptx"),
        "application/octet-stream",
        mode=DependencyMode.BUILTIN,
    )

    assert "Title of the first slide" in result.text


# ---------------------------------------------------------------------------
# DOC-38 -- .odt / .ods
# ---------------------------------------------------------------------------


def test_odt_text_and_headings_are_read():
    """DOC-38: ODF is zip+XML like OOXML, so it is a part-name map over the
    reader that already exists -- not a new parser.
    """
    result = _convert("lo_example.odt", ODT_CT)

    assert "What is LibreOffice?" in result.text
    assert "Free as in Freedom, now and forever" in result.text
    outline = result.structure["outline"]
    assert [entry["text"] for entry in outline][:1] == ["Do more – easily, quickly"]
    assert all(entry["level"] >= 1 for entry in outline)
    assert "# Do more – easily, quickly" in result.markdown


def test_ods_cells_are_read_as_rows():
    result = _convert("lo_example_test.ods", ODS_CT)

    assert "test" in result.text
    assert result.structure["sheet_names"] == ["Munkalap1"]
    assert result.structure["sheet_count"] == 1


def test_an_odf_file_is_recognised_from_its_mimetype_part():
    """ODF's ``mimetype`` part is stored FIRST and uncompressed precisely so a
    reader can identify the file without trusting the server's header.
    """
    result = document_pipeline.convert_document(
        _fixture("lo_example_test.ods"),
        "application/octet-stream",
        mode=DependencyMode.BUILTIN,
    )

    assert "test" in result.text


# ---------------------------------------------------------------------------
# the paired negative -- Ruling 6 calls this the mission-critical half
# ---------------------------------------------------------------------------


def _zipped(parts: dict) -> bytes:
    import io
    import zipfile

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, blob in parts.items():
            archive.writestr(name, blob)
    return out.getvalue()


@pytest.mark.parametrize(
    ("label", "blob"),
    [
        ("a plain zip of text", _zipped({"notes/readme.txt": "hello"})),
        # An EPUB has ODF's `mimetype` part and none of its content. Routing on
        # that part alone -- which is what identifies a real .odt -- would send
        # it to the ODF reader and get an empty extraction back.
        (
            "an epub",
            _zipped(
                {
                    "mimetype": "application/epub+zip",
                    "META-INF/container.xml": "<container/>",
                    "OEBPS/ch1.xhtml": "<html><body>chapter</body></html>",
                }
            ),
        ),
        ("a jar", _zipped({"META-INF/MANIFEST.MF": "Manifest-Version: 1.0"})),
        # Ruling 6 names this one: a legacy OLE .doc is where a builtin parser
        # most plausibly produces plausible garbage.
        ("a legacy .doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 512),
        ("a pptx shell with no slides", _zipped({"ppt/presentation.xml": "<p:presentation/>"})),
        ("a truncated zip", b"PK\x03\x04" + b"\x00" * 40),
    ],
    # ZIP entries carry the current time, so IDs made from the bytes differ
    # between xdist workers.
    ids=["plain-zip", "epub", "jar", "legacy-doc", "empty-pptx", "truncated-zip"],
)
def test_a_container_that_is_no_office_format_serves_nothing(label, blob):
    """Ruling 6 calls this the mission-critical half, and it is: adding three
    container formats must not turn "I cannot read this" into a plausible empty
    answer, and routing a ZIP on its part names must not widen what gets
    ACCEPTED as well as what gets read.
    """
    with pytest.raises(document_pipeline.UnsupportedDocumentType):
        document_pipeline.convert_document(
            blob, "application/octet-stream", mode=DependencyMode.BUILTIN
        )
