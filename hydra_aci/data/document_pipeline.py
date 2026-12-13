"""hydra_aci.data.document_pipeline — binary-document (PDF/DOCX/XLSX)
conversion pipeline (plan.md Task 3A, a genuinely new capability: no
PDF/DOCX text-extraction existed anywhere in the tree before this module).

Three rungs, tried in order:

  (a) ``core_local`` -- a zero-extra-dependency, in-tree parser (raw PDF
      content-stream text extraction + DOCX/XLSX zip+XML text extraction).
      Works in ``DependencyMode.BUILTIN`` with nothing installed beyond the
      base wheel. This is the ALWAYS-AVAILABLE baseline.
  (b) ``docling`` -- a lazy ``optional_accelerator`` rung wired through
      ``runtime.upstreams.worker_for("docling", mode)``. It runs only in
      explicit augmented mode and falls back truthfully when unavailable.
  (c) an OCR sub-rung (PaddleOCR/onnxruntime), invoked ONLY when rung (a)/
      (b) reports a low-text-density/scanned-image page -- never a first
      choice, never a hosted OCR API. Also gated the same way through
      ``runtime.upstreams.worker_for``, so it degrades to a truthful
      ``ocr_unavailable`` result rather than crashing when unavailable.

This module never fetches a URL itself (invariant 6): bytes are always
pre-fetched by the existing EgressPolicy-gated fetch path and handed in.
"""

from __future__ import annotations

import bisect
import datetime
import io
import posixpath
import re
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple
from xml.etree import ElementTree as ET

from ..runtime import upstreams
from ..runtime.dependency_mode import DependencyMode
from .table_model import Table, names_a_delimited_file, parse_csv_table

_PDF_CONTENT_TYPES = frozenset({"application/pdf"})
_DOCX_CONTENT_TYPES = frozenset(
    {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        # A macro-enabled document is the same part layout with a different
        # extension; refusing it would be refusing the format over its suffix.
        "application/vnd.ms-word.document.macroenabled.12",
    }
)
_XLSX_CONTENT_TYPES = frozenset(
    {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-excel.sheet.macroenabled.12",
    }
)
_PPTX_CONTENT_TYPES = frozenset(
    {
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.openxmlformats-officedocument.presentationml.slideshow",
        "application/vnd.ms-powerpoint.presentation.macroenabled.12",
    }
)
#: OpenDocument is ZIP+XML exactly as OOXML is, so these are a part-name map
#: over the reader that already exists -- not a new parser (Ruling 6, P2).
_ODF_CONTENT_TYPES = frozenset(
    {
        "application/vnd.oasis.opendocument.text",
        "application/vnd.oasis.opendocument.text-template",
        "application/vnd.oasis.opendocument.spreadsheet",
        "application/vnd.oasis.opendocument.spreadsheet-template",
        "application/vnd.oasis.opendocument.presentation",
        "application/vnd.oasis.opendocument.presentation-template",
    }
)
#: DATA-10 / DOC-36. Delimited text is a DOCUMENT, not a wall of characters:
#: it has columns, a row count, and cells that can be looked up by header.
#: ``application/csv`` and ``application/x-csv`` are non-standard but widely
#: served; ``text/tab-separated-values`` is the registered TSV type.
_CSV_CONTENT_TYPES = frozenset(
    {
        "text/csv",
        "application/csv",
        "application/x-csv",
        "text/comma-separated-values",
        "text/tab-separated-values",
        "text/tsv",
    }
)

#: Below this many extracted characters per page, a PDF is treated as a
#: scanned-image/low-text-density page (candidate for the OCR sub-rung).
_LOW_TEXT_DENSITY_CHARS_PER_PAGE = 40
DOCUMENT_ADAPTER_TIMEOUT_SECONDS = 90.0
OCR_ADAPTER_TIMEOUT_SECONDS = 90.0

#: Every harvest in this module runs unattended over a document of unknown
#: size, so each one states its own bound rather than trusting the input.
MAX_DOCUMENT_LINKS = 200
MAX_OUTLINE_ENTRIES = 500
MAX_FORM_FIELDS = 1000
MAX_SIGNATURES = 32
#: A field tree deeper than this is malformed or hostile; either way it is not
#: worth an unbounded walk over a stranger's file.
MAX_FIELD_TREE_DEPTH = 12
MAX_TRACKED_CHANGES = 500
MAX_COMMENTS = 200
MAX_EMBEDDED_IMAGES = 200
MAX_SLIDES = 500


class UnsupportedDocumentType(ValueError):
    """*content_type* (and content sniffing) matched no known document rung."""


@dataclass(frozen=True)
class DocumentResult:
    """The typed result every ``convert_document`` call returns."""

    text: str
    markdown: str
    page_count: Optional[int]
    structure: Dict[str, Any]
    provenance: Dict[str, Any]
    #: Typed tables the document carried, in document order. A SEPARATE field
    #: rather than an entry in ``structure`` on purpose: ``structure`` is
    #: splatted into ``FetchResult.metadata``, which is logged and JSON-rendered,
    #: and a dataclass in there is a crash at the serialisation boundary. Empty
    #: means "no table was modelled" -- so nothing downstream may report a row
    #: count for this document.
    tables: Tuple["Table", ...] = ()


@dataclass
class _CoreExtraction:
    text: str
    page_count: Optional[int]
    low_text_density: bool
    #: Format-specific facts about the document itself (title, author,
    #: encryption) as opposed to its body text.
    info: Dict[str, Any] = field(default_factory=dict)
    #: A richer rendering of the SAME text when the format carries structure
    #: worth showing (docx heading levels, one xlsx sheet per section).
    #: ``None`` means "the plain text is the best rendering there is".
    markdown: Optional[str] = None
    #: Typed tables this format resolved. Carried through to ``DocumentResult``.
    tables: Tuple["Table", ...] = ()


def _normalize_content_type(content_type: str) -> str:
    return (content_type or "").split(";")[0].strip().lower()


def _local_attr(node: ET.Element, local_name: str) -> Optional[str]:
    """Read an attribute by its LOCAL name, whatever namespace prefix it wears.

    OOXML writes ``r:id`` in one part and a bare ``Id`` in another, and the
    namespace URI differs between the transitional and strict flavours of the
    same format. Matching the local name is the mechanism; matching a
    fully-qualified string would be matching one producer's output.
    """
    for key, value in node.attrib.items():
        if key.rsplit("}", 1)[-1] == local_name:
            return value
    return None


_DIGIT_RUN_RE = re.compile(r"(\d+)")


def _natural_sorted(values: Iterable[str]) -> List[str]:
    """Sort so ``sheet2`` precedes ``sheet10``.

    A lexical sort of zip part names puts ``sheet10.xml`` between ``sheet1.xml``
    and ``sheet2.xml``, which shuffled every workbook from ten tabs on.
    """

    def key(value: str) -> List[Tuple[int, int, str]]:
        return [
            (0, int(part), "") if part.isdigit() else (1, 0, part)
            for part in _DIGIT_RUN_RE.split(value)
        ]

    return sorted(values, key=key)


# ---------------------------------------------------------------------------
# PDF: raw content-stream text extraction (no docling/paddleocr).
# ---------------------------------------------------------------------------

_STREAM_RE = re.compile(rb"(<<(?:[^<>]|<<[^<>]*>>)*>>)\s*stream\r?\n(.*?)\s*endstream", re.DOTALL)
_STRING_RE = re.compile(rb"\((?:[^()\\]|\\.)*\)", re.DOTALL)
_PAGE_RE = re.compile(rb"/Type\s*/Page\b")
#: The trailer's /Info reference ("/Info 5 0 R") and encryption marker.
_INFO_REF_RE = re.compile(rb"/Info\s+(\d+)\s+(\d+)\s+R")
_ENCRYPT_RE = re.compile(rb"/Encrypt\s+\d+\s+\d+\s+R|/Encrypt\s*<<")
#: XMP metadata packets, which most real PDFs carry as plain XML even when
#: their /Info dictionary is locked inside a compressed object stream.
_XMP_PACKET_RE = re.compile(rb"<x:xmpmeta.*?</x:xmpmeta>", re.DOTALL)
_XMP_TITLE_RE = re.compile(rb"<dc:title>.*?<rdf:li[^>]*>(.*?)</rdf:li>", re.DOTALL)
_XMP_CREATOR_RE = re.compile(rb"<dc:creator>.*?<rdf:li[^>]*>(.*?)</rdf:li>", re.DOTALL)
_XMP_CREATED_RE = re.compile(rb"<xmp:CreateDate>(.*?)</xmp:CreateDate>", re.DOTALL)

#: A literal string or TJ array immediately followed by a text-showing
#: operator. Anything else in the stream is not text a reader sees.
_TEXT_SHOW_RE = re.compile(
    rb"(\((?:[^()\\]|\\.)*\)|\[(?:[^\[\]\\]|\\.)*\])\s*(?:TJ|Tj|'|\")",
    re.DOTALL,
)
#: Cheap pre-check: a stream with no text operator is not a content stream.
_TEXT_OPERATOR_RE = re.compile(rb"(?:TJ|Tj)\b|BT\b")
#: The alternating members of a TJ array: literal strings, HEX strings (a
#: subset font shows its glyph codes that way) and kerning numbers.
_TJ_ITEM_RE = re.compile(
    rb"(\((?:[^()\\]|\\.)*\))|<([0-9A-Fa-f\s]*)>|(-?\d+(?:\.\d+)?)", re.DOTALL
)
#: One pass over a content stream in DOCUMENT ORDER, yielding either a font
#: selection (``/F1 16.1 Tf``) or a shown string. The two have to be read
#: together: which /ToUnicode map turns ``<01020303>`` into letters depends on
#: which font was selected before it.
_TEXT_TOKEN_RE = re.compile(
    rb"/(?P<font>[^\s/<>\[\]{}()%]{1,64})[\s\d.+-]{0,32}\bTf"
    rb"|(?P<move>(?:-?[\d.]+\s+){2,6}(?:Td|TD|Tm)|\bT\*)"
    rb"|(?P<show>\((?:[^()\\]|\\.)*\)|\[(?:[^\[\]\\]|\\.)*\]|<[0-9A-Fa-f\s]{0,8192}>)"
    rb"\s*(?P<op>TJ|Tj|'|\")",
    re.DOTALL,
)
_MOVE_NUMBER_RE = re.compile(rb"-?[\d.]+")
#: A kern at least this negative (thousandths of an em) is a word space rather
#: than letter spacing. Real word gaps measure -200 to -300; intra-word kerning
#: stays well inside 100.
_TJ_WORD_GAP = 100.0

_SIMPLE_ESCAPES = {
    b"n": b"\n",
    b"r": b"\r",
    b"t": b"\t",
    b"b": b"\b",
    b"f": b"\f",
    b"(": b"(",
    b")": b")",
    b"\\": b"\\",
}


def _pdf_string_bytes(raw: bytes) -> bytes:
    """Unescape a PDF literal-string body to the BYTES it stands for.

    Split out from ``_decode_pdf_string`` because those bytes are two
    different things depending on the font: characters in a standard
    encoding, or a subset font's own glyph codes that only become letters
    through its /ToUnicode CMap. The unescaping is identical either way; the
    interpretation is not, so it happens one level up.
    """
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        c = raw[i : i + 1]
        if c == b"\\" and i + 1 < n:
            nxt = raw[i + 1 : i + 2]
            if nxt in _SIMPLE_ESCAPES:
                out += _SIMPLE_ESCAPES[nxt]
                i += 2
                continue
            if nxt.isdigit():
                j = i + 1
                octal = b""
                while j < n and len(octal) < 3 and raw[j : j + 1].isdigit():
                    octal += raw[j : j + 1]
                    j += 1
                try:
                    out.append(int(octal, 8) & 0xFF)
                except ValueError:
                    pass
                i = j
                continue
            if nxt == b"\n":
                i += 2
                continue
            if nxt == b"\r":
                i += 2 if i + 2 > n or raw[i + 2 : i + 3] != b"\n" else 3
                continue
            out += nxt
            i += 2
            continue
        out += c
        i += 1
    return bytes(out)


def _decode_pdf_string(raw: bytes) -> str:
    """Decode a PDF literal-string body (already stripped of its outer
    parens) as text in a standard encoding -- the reading that applies when
    no /ToUnicode CMap says otherwise.
    """
    out = _pdf_string_bytes(raw)
    # Per the PDF spec a text string may be UTF-16BE, marked by a leading BOM.
    # Decoded as Latin-1 instead, every character of it arrives interleaved with
    # NULs and is then discarded as unreadable -- real text thrown away.
    if out[:2] == b"\xfe\xff":
        return out[2:].decode("utf-16-be", errors="replace")
    return out.decode("latin-1", errors="replace")


#: A shown string must be at least this printable to count as text. Below it,
#: the bytes are a subset font's own codes rather than characters.
_READABLE_RATIO = 0.8
#: ...and at least this ASCII. Subset-font codes scatter across the upper half
#: of Latin-1, where real Latin prose only ever visits occasionally.
_ASCII_RATIO = 0.5


#: Whitespace a TYPESETTER legitimately emits. ``str.isprintable()`` is False
#: for EVERY space character except U+0020 -- NO-BREAK SPACE, EM SPACE, EN SPACE,
#: NARROW NO-BREAK SPACE, IDEOGRAPHIC SPACE, and the ASCII controls that end
#: lines and pages. MEASURED on census p60-280: one U+00A0 or U+2003 in a
#: correct sentence put it under the printability bar and threw it away --
#: 'individuals under the age of 15.\xa0' and 72 others like it. So the question
#: the bar asks is "is this a character a document is made of", and a space
#: separator (Unicode category Zs/Zl/Zp) always is.
#:
#: Stated as CATEGORIES rather than as ``str.isspace()`` on purpose: isspace()
#: is also true of U+0085 NEL and the C0 information separators, which are
#: exactly the C1/C0 debris a misattributed CMap produces. Widening the bar to
#: real typography must not widen it to control characters.
_SEPARATOR_CATEGORIES = frozenset({"Zs", "Zl", "Zp"})
_ASCII_WHITESPACE = frozenset("\t\n\r\f\v")


def _is_document_character(ch: str) -> bool:
    """Whether *ch* is a character a document is legitimately made of."""
    return (
        ch.isprintable()
        or ch in _ASCII_WHITESPACE
        or unicodedata.category(ch) in _SEPARATOR_CATEGORIES
    )


def printable_ratio(text: str) -> float:
    """The share of *text* that is characters rather than debris.

    ONE definition, shared by both bars below AND by the ladder's serving guard
    in ``fetch_ladder``, so "printable" cannot come to mean three different
    things at three rungs of one read.
    """
    if not text:
        return 0.0
    return sum(1 for ch in text if _is_document_character(ch)) / len(text)


def _is_readable(text: str) -> bool:
    """Whether *text* is characters a reader would recognise.

    A PDF can show text through a SUBSET font whose byte codes only map to
    letters via a ToUnicode CMap. Decoded without that map the bytes scatter
    across the C1 control range and the upper half of Latin-1 -- so two tests
    apply, and both state what this parser can actually decode rather than
    guessing at a document's language:

    * printable, which rejects the C1 controls; and
    * mostly ASCII, because a standard font encoding IS Latin. Text needing a
      CMap is beyond this parser either way (the documented ceiling), so a
      string that is mostly high bytes is font codes, not prose. Accented Latin
      text stays comfortably above the bar -- "café au lait" is 11/12 ASCII.
    """
    if not text:
        return False
    if printable_ratio(text) < _READABLE_RATIO:
        return False
    ascii_chars = sum(1 for ch in text if ch < "\x80")
    return ascii_chars / len(text) >= _ASCII_RATIO


#: Text that came through a /ToUnicode CMap is the PRODUCER'S OWN statement of
#: what its glyphs mean, so it should be essentially all printable. The 0.8 bar
#: the latin-1 path uses would let ~85%-printable near-garbage from a broken or
#: misattributed map through as content, and a wrong letter is worse than no
#: letter.
_CMAP_PRINTABLE_RATIO = 0.99


def _is_cmap_text_readable(text: str) -> bool:
    """The serving bar for CMap-decoded text.

    Deliberately WITHOUT the ASCII-density half of ``_is_readable``. That half
    states what the latin-1 path can decode -- without a map, a mostly-high-byte
    string IS font codes. A string decoded through the document's own map has
    different provenance, and holding it to an ASCII bar would make every CJK
    document unreadable by construction: a "cannot do this" carve-out, which is
    exactly what this project forbids.
    """
    if not text:
        return False
    return printable_ratio(text) >= _CMAP_PRINTABLE_RATIO


# ---------------------------------------------------------------------------
# /ToUnicode CMaps -- the difference between a subset font's glyph codes and
# letters. MEASURED: the W3C sample PDF's content stream is `<01020303> Tj`,
# `<04> Tj` ...; without the map it extracts to nothing at all, and most
# professionally produced PDFs are shown through subset fonts.
# ---------------------------------------------------------------------------

#: Every object this walks is of unknown size, so each bound is stated.
_MAX_OBJECT_DICT_BYTES = 16384
_MAX_PDF_OBJECTS = 100_000
_MAX_CMAP_ENTRIES = 65_536
_MAX_BFRANGE_SPAN = 65_536
_MAX_DICT_NESTING = 64

_OBJ_HEADER_RE = re.compile(rb"(?<![0-9])(\d{1,9})\s+(\d{1,5})\s+obj\b")
_HEX_TOKEN_RE = re.compile(rb"<([0-9A-Fa-f\s]*)>")
_CODESPACE_RE = re.compile(rb"begincodespacerange(.*?)endcodespacerange", re.DOTALL)
_BFCHAR_RE = re.compile(rb"beginbfchar(.*?)endbfchar", re.DOTALL)
_BFRANGE_RE = re.compile(rb"beginbfrange(.*?)endbfrange", re.DOTALL)
#: ``<lo> <hi> <dst>`` or ``<lo> <hi> [<d1> <d2> ...]``.
_BFRANGE_ENTRY_RE = re.compile(
    rb"<([0-9A-Fa-f\s]*)>\s*<([0-9A-Fa-f\s]*)>\s*(?:<([0-9A-Fa-f\s]*)>|\[(.*?)\])",
    re.DOTALL,
)
_NAME_REF_RE = re.compile(rb"/([^\s/<>\[\]{}()%]{1,64})\s+(\d{1,9})\s+\d{1,5}\s+R")
#: ``/Type /Page`` -- and NOT ``/Pages``, the page-tree node.
_PAGE_TYPE_RE = re.compile(rb"/Type\s*/Page(?![a-zA-Z])")
#: A form XObject: content a page invokes rather than inlines.
_FORM_XOBJECT_RE = re.compile(rb"/Subtype\s*/Form(?![a-zA-Z])")
#: An embedded FONT PROGRAM as its own dictionary declares it. ``/Length1`` is
#: the uncompressed length a Type 1/TrueType program carries; the /Subtype names
#: are what a /FontFile3 stream uses.
_FONT_PROGRAM_DICT_RE = re.compile(
    rb"/Length1\s+\d|/Subtype\s*/(?:Type1C|CIDFontType0C|OpenType)(?![a-zA-Z])"
)
#: ...and as its own first bytes declare it, for the producers that write no
#: dictionary marker: sfnt/TrueType/OpenType/WOFF magic and a Type 1 program.
_FONT_PROGRAM_MAGIC = (
    b"\x00\x01\x00\x00",  # TrueType
    b"true",
    b"ttcf",
    b"OTTO",              # OpenType/CFF
    b"wOFF",
    b"%!PS",              # Type 1 (%!PS-AdobeFont / %!PS-TrueTypeFont)
)


def _hex_bytes(token: bytes) -> bytes:
    digits = re.sub(rb"\s", b"", token)
    if len(digits) % 2:
        # An odd digit count is padded with a trailing zero per the PDF spec.
        digits += b"0"
    try:
        return bytes.fromhex(digits.decode("ascii"))
    except ValueError:  # pragma: no cover - the regex admits only hex digits
        return b""


def _utf16be_text(raw: bytes) -> Optional[str]:
    """A /ToUnicode destination is UTF-16BE. Undecodable means UNKNOWN, not
    "replace it with something" -- a replacement character served as a letter
    is the silent wrongness this whole guard exists to stop."""
    if not raw:
        return None
    if len(raw) % 2:
        return raw.decode("latin-1")
    try:
        return raw.decode("utf-16-be")
    except UnicodeDecodeError:
        return None


@dataclass(frozen=True)
class _ToUnicodeCMap:
    """One font's glyph-code -> text map, with the code widths it declares."""

    mapping: Dict[bytes, str]
    code_lengths: Tuple[int, ...]
    #: Whether this font names a SPACE among its glyphs. If it does, the
    #: producer writes the gaps between words itself and the extractor must not
    #: add its own; if it does not, the gaps live in the geometry.
    emits_spaces: bool = False

    def decode(self, raw: bytes) -> Optional[str]:
        """Decode a whole shown string, or return ``None``.

        ALL-OR-NOTHING BY DESIGN. Dropping only the codes the map does not name
        turns "Dummy" into "Dumy" -- a confident misreading of the document,
        which is strictly worse than declining to read it.
        """
        if not raw:
            return None
        out: List[str] = []
        i = 0
        n = len(raw)
        while i < n:
            for width in self.code_lengths:
                text = self.mapping.get(raw[i : i + width])
                if text is not None:
                    out.append(text)
                    i += width
                    break
            else:
                return None
        return "".join(out)


def _parse_tounicode_cmap(stream_bytes: bytes) -> Optional[_ToUnicodeCMap]:
    """Parse the ``beginbfchar``/``beginbfrange`` sections of a CMap stream."""
    if b"beginbfchar" not in stream_bytes and b"beginbfrange" not in stream_bytes:
        return None
    lengths: set = set()
    for block in _CODESPACE_RE.findall(stream_bytes):
        for token in _HEX_TOKEN_RE.findall(block):
            code = _hex_bytes(token)
            if code:
                lengths.add(len(code))
    mapping: Dict[bytes, str] = {}

    for block in _BFCHAR_RE.findall(stream_bytes):
        tokens = _HEX_TOKEN_RE.findall(block)
        for src, dst in zip(tokens[0::2], tokens[1::2]):
            if len(mapping) >= _MAX_CMAP_ENTRIES:
                break
            code = _hex_bytes(src)
            text = _utf16be_text(_hex_bytes(dst))
            if code and text is not None:
                mapping[code] = text
                lengths.add(len(code))

    for block in _BFRANGE_RE.findall(stream_bytes):
        for match in _BFRANGE_ENTRY_RE.finditer(block):
            lo = _hex_bytes(match.group(1))
            hi = _hex_bytes(match.group(2))
            if not lo or len(lo) != len(hi):
                continue
            width = len(lo)
            lo_val = int.from_bytes(lo, "big")
            hi_val = int.from_bytes(hi, "big")
            if hi_val < lo_val or hi_val - lo_val > _MAX_BFRANGE_SPAN:
                continue
            lengths.add(width)
            if match.group(4) is not None:
                # The array form names every destination explicitly.
                for offset, token in enumerate(_HEX_TOKEN_RE.findall(match.group(4))):
                    if lo_val + offset > hi_val or len(mapping) >= _MAX_CMAP_ENTRIES:
                        break
                    text = _utf16be_text(_hex_bytes(token))
                    if text is not None:
                        mapping[(lo_val + offset).to_bytes(width, "big")] = text
                continue
            dst = _hex_bytes(match.group(3) or b"")
            base = _utf16be_text(dst)
            if base is None or not dst:
                continue
            # The range form increments the LAST UTF-16 code unit of the
            # destination, not the whole string.
            prefix, tail = base[:-1], ord(base[-1])
            for offset in range(hi_val - lo_val + 1):
                if len(mapping) >= _MAX_CMAP_ENTRIES:
                    break
                point = tail + offset
                if point > 0x10FFFF or 0xD800 <= point <= 0xDFFF:
                    break
                mapping[(lo_val + offset).to_bytes(width, "big")] = prefix + chr(point)

    if not mapping:
        return None
    if not lengths:
        lengths = {len(next(iter(mapping)))}
    return _ToUnicodeCMap(
        mapping=mapping,
        code_lengths=tuple(sorted(lengths)),
        emits_spaces=any(" " in text for text in mapping.values()),
    )


@dataclass
class _PdfObjects:
    """A minimal indirect-object index: enough to walk page -> /Resources ->
    /Font -> /ToUnicode, and nothing more.

    Objects are held as (buffer, start, stop) rather than as copied bytes.
    MEASURED: census p60-280 indexes 36,490 objects, and materialising each one
    up to its 16 KB bound is hundreds of megabytes of slicing for a handful of
    font dictionaries. ``bytes.find`` takes the same offsets and copies nothing,
    so the scan below stays cheap too.
    """

    dicts: Dict[int, Tuple[bytes, int, int]] = field(default_factory=dict)
    streams: Dict[int, bytes] = field(default_factory=dict)
    #: Every object number any ``/Type /Page`` names as its ``/Contents``, over
    #: EVERY definition of that page seen -- see ``add_dict``.
    page_contents: set = field(default_factory=set)
    #: Streams whose own dictionary says ``/Subtype /Form``: a form XObject is
    #: drawn onto the page that invokes it, so it carries page text too.
    form_streams: set = field(default_factory=set)
    #: Streams the document declares to be an embedded FONT PROGRAM.
    font_programs: set = field(default_factory=set)

    def add_dict(self, number: int, buffer: bytes, start: int, stop: int) -> None:
        stop = min(stop, start + _MAX_OBJECT_DICT_BYTES)
        # Noted BEFORE the shadowing rule below, and for every definition, on
        # purpose. Only one definition of an object number can win the index,
        # and which one is current is a question about the xref chain this
        # parser does not walk. MEASURED on arXiv 1706.03762: its page 1 exists
        # twice -- an /ObjStm original naming `/Contents 101 0 R` and an
        # incremental update naming `/Contents [ 101 0 R 5956 0 R ]`, where 5956
        # is the "arXiv:..." stamp -- and the stale copy wins the index. Since
        # this is an ALLOWLIST of streams that hold page text, taking the union
        # can only ever admit a real content stream, never invent one.
        self._note_page_contents(buffer, start, stop)
        if len(self.dicts) >= _MAX_PDF_OBJECTS and number not in self.dicts:
            return
        existing = self.dicts.get(number)
        # A PDF may be an incremental update, so a LATER definition wins -- but
        # only over another real dictionary. `N 0 obj` also occurs by accident
        # inside binary stream data, and that must never shadow the real object.
        if existing is not None and _opens_a_dict(*existing) and not _opens_a_dict(buffer, start, stop):
            return
        self.dicts[number] = (buffer, start, stop)

    def _note_page_contents(self, buffer: bytes, start: int, stop: int) -> None:
        # Bounded like every other harvest in this module: a stranger's file
        # does not get to decide how big this set grows. No document has more
        # content streams than it has objects.
        if len(self.page_contents) >= _MAX_PDF_OBJECTS:
            return
        # `bytes.find` over the buffer copies nothing, so only the few objects
        # that could be pages are ever materialised -- the same trick the font
        # association uses, and for the same reason (36,490 objects in census
        # p60-280).
        if buffer.find(b"/Page", start, stop) < 0:
            return
        body = buffer[start:stop]
        if _PAGE_TYPE_RE.search(body) is None:
            return
        self.page_contents.update(_referenced_objects(body, b"Contents"))

    def draws_on_a_page(self, number: Optional[int]) -> bool:
        """Whether the DOCUMENT says this stream is text a reader would see.

        A stream is page text when a page draws it: it is that page's
        ``/Contents``, or a form XObject the page invokes. Nothing else is --
        and no readability bar can stand in for this. MEASURED LIVE on arXiv
        1706.03762: two ``/AIPDFPrivateData3`` streams (Adobe Illustrator's
        private data, carrying no marker of their own) contributed 1,162
        characters of ASCII85-armoured binary to the served text, and every one
        of those characters is printable ASCII. Compressed binary of any size
        eventually contains a ``(...)Tj``-shaped run.

        When a file names no page contents AT ALL -- nothing to go on, not a
        statement that nothing is text -- this says yes and the stream falls
        through to the readability bars, exactly as before.
        """
        if number is not None and number in self.font_programs:
            return False
        if not self.page_contents and not self.form_streams:
            return True
        return number in self.page_contents or number in self.form_streams

    def body(self, number: int) -> Optional[bytes]:
        found = self.dicts.get(number)
        if found is None:
            return None
        buffer, start, stop = found
        return buffer[start:stop]


def _opens_a_dict(buffer: bytes, start: int, stop: int) -> bool:
    return buffer[start : min(stop, start + 64)].lstrip()[:2] == b"<<"


def _balanced_dict(body: bytes, start: int) -> Optional[bytes]:
    """The ``<< ... >>`` beginning at *start*, honouring nesting."""
    if body[start : start + 2] != b"<<":
        return None
    depth = 0
    i = start
    end = len(body)
    while i < end - 1:
        pair = body[i : i + 2]
        if pair == b"<<":
            depth += 1
            if depth > _MAX_DICT_NESTING:
                return None
            i += 2
            continue
        if pair == b">>":
            depth -= 1
            i += 2
            if depth == 0:
                return body[start:i]
            continue
        i += 1
    return None


def _resolve_dict(body: bytes, key: bytes, objects: _PdfObjects) -> Optional[bytes]:
    """``/Key 11 0 R`` (resolved through the index) or an inline ``/Key << >>``."""
    ref = re.search(rb"/" + key + rb"\s*(\d{1,9})\s+\d{1,5}\s+R", body)
    if ref is not None:
        return objects.body(int(ref.group(1)))
    inline = re.search(rb"/" + key + rb"\s*<<", body)
    if inline is not None:
        return _balanced_dict(body, inline.end() - 2)
    return None


def _referenced_objects(body: bytes, key: bytes) -> List[int]:
    """The object numbers ``/Key`` points at, whether one ref or an array."""
    array = re.search(rb"/" + key + rb"\s*\[(.*?)\]", body, re.DOTALL)
    if array is not None:
        return [int(num) for num in re.findall(rb"(\d{1,9})\s+\d{1,5}\s+R", array.group(1))]
    ref = re.search(rb"/" + key + rb"\s*(\d{1,9})\s+\d{1,5}\s+R", body)
    return [int(ref.group(1))] if ref is not None else []


def _expand_object_stream(dict_bytes: bytes, body: bytes, objects: _PdfObjects) -> None:
    """Index the objects packed inside an inflated ``/ObjStm``.

    MEASURED on the corpus: arXiv 1706.03762 keeps ALL 23 of its /ToUnicode
    maps in object streams and census p60-280 keeps 9 there. A parser that
    reads only plain objects finds none of them -- i.e. finds them in almost no
    professionally produced PDF.
    """

    def _int_field(name: bytes) -> Optional[int]:
        found = re.search(rb"/" + name + rb"\s+(\d{1,9})\b", dict_bytes)
        return int(found.group(1)) if found is not None else None

    count = _int_field(b"N")
    first = _int_field(b"First")
    if count is None or first is None or first > len(body):
        return
    header = body[:first].split()
    pairs: List[Tuple[int, int]] = []
    for num_token, offset_token in zip(header[0::2], header[1::2]):
        if len(pairs) >= count:
            break
        try:
            pairs.append((int(num_token), int(offset_token)))
        except ValueError:
            return
    ordered = sorted(range(len(pairs)), key=lambda i: pairs[i][1])
    for position, index in enumerate(ordered):
        number, offset = pairs[index]
        start = first + offset
        if position + 1 < len(ordered):
            stop = first + pairs[ordered[position + 1]][1]
        else:
            stop = len(body)
        objects.add_dict(number, body, start, stop)


def _content_stream_fonts(
    objects: _PdfObjects,
) -> Tuple[Dict[int, Dict[str, Optional[_ToUnicodeCMap]]], int]:
    """Map each page's CONTENT STREAM object to the fonts it can select.

    The association is the page's own ``/Resources /Font`` dictionary, which is
    the only statement in the file about which map applies to which code. A
    name present with a ``None`` value means "this font declares no /ToUnicode"
    -- which is different from "we do not know what font is active", and the
    difference decides whether a hex string may be decoded at all.
    """
    cmap_cache: Dict[int, Optional[_ToUnicodeCMap]] = {}

    def _cmap(number: int) -> Optional[_ToUnicodeCMap]:
        if number not in cmap_cache:
            stream = objects.streams.get(number)
            cmap_cache[number] = _parse_tounicode_cmap(stream) if stream else None
        return cmap_cache[number]

    per_stream: Dict[int, Dict[str, Optional[_ToUnicodeCMap]]] = {}
    for buffer, start, stop in list(objects.dicts.values()):
        # A find over the buffer copies nothing; only the few objects that could
        # be pages are ever materialised.
        if buffer.find(b"/Page", start, stop) < 0:
            continue
        body = buffer[start:stop]
        if not _PAGE_TYPE_RE.search(body):
            continue
        contents = _referenced_objects(body, b"Contents")
        if not contents:
            continue
        resources = _resolve_dict(body, b"Resources", objects)
        if resources is None:
            continue
        fonts_dict = _resolve_dict(resources, b"Font", objects)
        if fonts_dict is None:
            continue
        fonts: Dict[str, Optional[_ToUnicodeCMap]] = {}
        for match in _NAME_REF_RE.finditer(fonts_dict):
            font_body = objects.body(int(match.group(2)))
            name = match.group(1).decode("latin-1")
            if font_body is None:
                fonts[name] = None
                continue
            targets = _referenced_objects(font_body, b"ToUnicode")
            fonts[name] = _cmap(targets[0]) if targets else None
        if fonts:
            for number in contents:
                per_stream.setdefault(number, {}).update(fonts)

    mapped_fonts = len(
        {id(cmap) for fonts in per_stream.values() for cmap in fonts.values() if cmap is not None}
    )
    return per_stream, mapped_fonts


def _extract_text_from_content_stream(
    stream_bytes: bytes,
    fonts: Optional[Dict[str, Optional[_ToUnicodeCMap]]] = None,
) -> str:
    """Pull the text a reader would SEE out of one PDF stream.

    Only the operands of the text-showing operators count -- ``Tj``, ``TJ``,
    ``'`` and ``"``. Harvesting every ``(...)`` pair instead, which is what this
    did, means every stream in the file contributes: MEASURED LIVE, an embedded
    CIDFont program returned 2,276 characters of mojibake for the W3C sample and
    the IRS fw9 returned 56,282 characters of its own XFA JavaScript. Both were
    served as the document's content.

    A stream carrying no text operator at all is not a content stream, so it
    contributes nothing rather than being scanned for incidental parentheses.

    *fonts* is the page's ``/Resources /Font`` dictionary as ``name -> map``.
    With it, the bytes of a subset font's shown string become the letters the
    producer said they are. Without it a HEX string contributes NOTHING: it is
    glyph indices into a font we cannot name, and guessing at them is how a
    parser gap becomes a wrong answer.
    """
    if not _TEXT_OPERATOR_RE.search(stream_bytes):
        return ""
    parts: list[str] = []
    active: Optional[_ToUnicodeCMap] = None
    #: Whether the PREVIOUS shown string came from a font that emits its own
    #: space glyphs, and whether the stream has moved to a new line since.
    previous_self_spacing = False
    new_line = False
    last_matrix_y: Optional[float] = None
    for match in _TEXT_TOKEN_RE.finditer(stream_bytes):
        selected = match.group("font")
        if selected is not None:
            # `/F1 16.1 Tf` -- from here on, F1's map is the one that applies.
            active = (fonts or {}).get(selected.decode("latin-1"))
            continue
        move = match.group("move")
        if move is not None:
            new_line = new_line or _is_a_new_line(move, last_matrix_y)
            if move.endswith(b"Tm"):
                numbers = _MOVE_NUMBER_RE.findall(move)
                last_matrix_y = float(numbers[5]) if len(numbers) >= 6 else last_matrix_y
            continue
        operand = match.group("show")
        if match.group("op") in (b"'", b'"'):
            # Both operators mean "move to the next line, then show".
            new_line = True
        used_cmap = False
        if operand.startswith(b"["):
            # A TJ array interleaves string fragments with kerning numbers, and
            # THE NUMBERS CARRY THE SPACES. A LaTeX PDF emits no space character
            # at all: `[(Recurrent)-264(neural)-264(netw)10(orks,)]TJ` is
            # "Recurrent neural networks," where -264 is a word gap and 10 is
            # intra-word letter spacing. Dropping the numbers welded every
            # sentence into one token -- measured live on arXiv 1706.03762.
            fragments: list[str] = []
            undecodable = False
            for item in _TJ_ITEM_RE.finditer(operand):
                literal = item.group(1)
                if literal is not None:
                    decoded, via_cmap = _show_string(_pdf_string_bytes(literal[1:-1]), active)
                    if decoded is None:
                        undecodable = True
                        break
                    used_cmap = used_cmap or via_cmap
                    fragments.append(decoded)
                    continue
                hex_token = item.group(2)
                if hex_token is not None:
                    decoded, via_cmap = _show_string(_hex_bytes(hex_token), active, hex_string=True)
                    if decoded is None:
                        # One unnamed glyph forfeits the WHOLE array: dropping
                        # just that code silently rewrites the sentence.
                        undecodable = True
                        break
                    used_cmap = used_cmap or via_cmap
                    fragments.append(decoded)
                    continue
                try:
                    kern = float(item.group(3))
                except (TypeError, ValueError):  # pragma: no cover - regex guarantees a number
                    continue
                if kern <= -_TJ_WORD_GAP:
                    fragments.append(" ")
            if undecodable:
                continue
            text: Optional[str] = "".join(fragments)
        elif operand.startswith(b"<"):
            text, used_cmap = _show_string(_hex_bytes(operand[1:-1]), active, hex_string=True)
        else:
            text, used_cmap = _show_string(_pdf_string_bytes(operand[1:-1]), active)
        if not text:
            continue
        if used_cmap:
            if not _is_cmap_text_readable(text):
                continue
        elif not _is_readable(text):
            continue
        self_spacing = used_cmap and active is not None and active.emits_spaces
        # A SEPARATOR IS NOT FREE. Joining every shown string with " " was
        # correct while the only readable strings were whole words, but a
        # subset font emits its OWN space glyphs and a producer splits a single
        # word across several `Tj`s: "Dummy PDF file" arrived as
        # "Dumm y   PDF  fi le". Where the font supplies the spaces, the
        # stream's own positioning decides -- a new line separates, a
        # horizontal advance does not -- and where it does not, nothing changes.
        if parts:
            if previous_self_spacing and self_spacing:
                parts.append("\n" if new_line else "")
            else:
                parts.append(" ")
        parts.append(text)
        previous_self_spacing = self_spacing
        new_line = False
    return "".join(parts)


def _is_a_new_line(move: bytes, last_matrix_y: Optional[float]) -> bool:
    """Did this positioning operator move the text cursor DOWN a line?

    ``T*`` always does. ``Td``/``TD`` do when their vertical operand is
    non-zero. ``Tm`` sets an absolute matrix, so it does when its ``f``
    component differs from the previous one.
    """
    if move.endswith(b"T*"):
        return True
    numbers = _MOVE_NUMBER_RE.findall(move)
    try:
        if move.endswith(b"Tm"):
            if len(numbers) < 6 or last_matrix_y is None:
                return False
            return float(numbers[5]) != last_matrix_y
        return len(numbers) >= 2 and float(numbers[-1]) != 0.0
    except ValueError:  # pragma: no cover - the regex admits only numbers
        return False


def _show_string(
    raw: bytes,
    active: Optional[_ToUnicodeCMap],
    *,
    hex_string: bool = False,
) -> Tuple[Optional[str], bool]:
    """One shown string -> (text, came-through-a-CMap), or (None, _) to drop it.

    A font's /ToUnicode map is authoritative where it exists and covers the
    string, so it is preferred. Where it does not, a LITERAL string falls back
    to the standard-encoding reading that has always been served, and a HEX
    string -- which is only ever glyph codes -- is dropped.
    """
    if not raw:
        return (None, False)
    if active is not None:
        decoded = active.decode(raw)
        if decoded is not None:
            return (decoded, True)
    if hex_string:
        return (None, False)
    if raw[:2] == b"\xfe\xff":
        return (raw[2:].decode("utf-16-be", errors="replace"), False)
    return (raw.decode("latin-1", errors="replace"), False)


#: A link annotation's URI action: ``/A << /S /URI /URI (https://...) >>``.
_URI_ACTION_RE = re.compile(rb"/URI\s*(\((?:[^()\\]|\\.)*\))", re.DOTALL)
#: Schemes a reader could actually follow. A ``/URI`` naming a relative path or
#: a ``/JavaScript`` action is not a link, and serving it as one is the silent
#: wrongness this module exists to avoid.
_FOLLOWABLE_SCHEMES = ("http://", "https://", "mailto:", "ftp://", "ftps://")


def _collect_uri_annotations(blob: bytes, into: List[str], seen: set) -> None:
    """Harvest link-annotation targets out of one blob of PDF object bytes.

    Called for the raw file AND for every stream this parser inflates, because
    a real producer puts its page objects -- annotations included -- inside a
    compressed ``/ObjStm``, where a scan of the raw bytes finds nothing.
    Bounded by ``MAX_DOCUMENT_LINKS``: a link list is a convenience, not the
    document's content.
    """
    if b"/URI" not in blob:
        return
    for match in _URI_ACTION_RE.finditer(blob):
        if len(into) >= MAX_DOCUMENT_LINKS:
            return
        uri = _decode_pdf_string(match.group(1)[1:-1]).strip()
        if not uri.lower().startswith(_FOLLOWABLE_SCHEMES):
            continue
        if uri in seen:
            continue
        seen.add(uri)
        into.append(uri)


def _inflate(stream_bytes: bytes) -> bytes:
    """Inflate a FlateDecode stream, keeping whatever it can decode.

    ``zlib.decompress`` is all-or-nothing, and both of its failure modes are
    routine in real files:

    * the stream regex strips whitespace before ``endstream``, and deflate
      output ends on an arbitrary byte -- when that byte is 0x0a or 0x20 it is
      eaten and the stream no longer inflates. MEASURED: the W3C sample PDF,
      13,264 real bytes, parsed to ZERO characters this way.
    * egress caps a body at 2 MB, so a large document arrives genuinely cut.

    ``decompressobj`` returns the bytes it managed to inflate instead of
    raising, which turns both into partial text rather than nothing.
    """
    try:
        return zlib.decompress(stream_bytes)
    except zlib.error:
        pass
    try:
        return zlib.decompressobj().decompress(stream_bytes)
    except zlib.error:
        return b""


def _pdf_document_info(content: bytes) -> Dict[str, Any]:
    """Facts about the PDF itself: its /Info dictionary and whether it is
    encrypted.

    "Who wrote this and when" is a question no amount of body text answers, and
    an encrypted file whose streams simply refuse to inflate is indistinguishable
    from a parser bug unless it says so. Both live in the trailer, so neither
    needs a full object-graph parse -- the /Info reference is resolved by
    finding that one numbered object.
    """
    info: Dict[str, Any] = {"encrypted": bool(_ENCRYPT_RE.search(content))}
    ref = _INFO_REF_RE.search(content)
    if ref is None:
        return info
    obj = re.search(
        rb"(?<![0-9])" + re.escape(ref.group(1)) + rb"\s+" + re.escape(ref.group(2)) + rb"\s+obj(.*?)endobj",
        content,
        re.DOTALL,
    )
    if obj is None:
        return info
    for key, name in (("Title", "title"), ("Author", "author"), ("CreationDate", "created")):
        found = re.search(rb"/" + key.encode() + rb"\s*(\((?:[^()\\]|\\.)*\))", obj.group(1), re.DOTALL)
        if found is not None:
            value = _decode_pdf_string(found.group(1)[1:-1]).strip()
            if value:
                info[name] = value
    return info


def _xmp_document_info(content: bytes, body_text: str) -> Dict[str, Any]:
    """Recover title/author/date from XMP, choosing the DOCUMENT's packet.

    Most real PDFs keep no readable /Info -- it lives in a compressed object
    stream -- but their XMP packets sit in the file as plain XML. The catch is
    that embedded figures carry their own XMP: census p60-280 holds fifteen
    packets, thirteen of them titled "Figure 1".."Figure 11", and taking the
    first yields a confidently wrong title. ``pdf:Producer`` does not separate
    them (every embedded figure has one either).

    So the document itself decides: a document's title is on its cover page, so
    the candidate appearing EARLIEST in the extracted body text wins. That is a
    property of the document rather than a convention about how writers order
    packets. With one packet there is nothing to choose and it is used as-is.
    """
    packets = _XMP_PACKET_RE.findall(content)
    if not packets:
        return {}

    def _field(packet: bytes, pattern: "re.Pattern[bytes]") -> Optional[str]:
        found = pattern.search(packet)
        if found is None:
            return None
        value = found.group(1).decode("utf-8", errors="replace").strip()
        return value or None

    candidates = []
    for packet in packets:
        title = _field(packet, _XMP_TITLE_RE)
        if title is not None:
            candidates.append((title, packet))

    chosen: Optional[bytes] = None
    if len(candidates) == 1:
        chosen = candidates[0][1]
    elif candidates:
        cover = body_text[:4000]
        placed = [(cover.find(title), packet) for title, packet in candidates]
        found_on_cover = [(at, packet) for at, packet in placed if at >= 0]
        # Falling back to the last packet: the catalog's metadata is written
        # after the resources it references.
        chosen = min(found_on_cover)[1] if found_on_cover else candidates[-1][1]

    info: Dict[str, Any] = {}
    if chosen is not None:
        title = _field(chosen, _XMP_TITLE_RE)
        if title:
            info["title"] = title
        author = _field(chosen, _XMP_CREATOR_RE)
        if author:
            info["author"] = author
    for packet in packets:
        created = _field(packet, _XMP_CREATED_RE)
        if created:
            info.setdefault("created", created)
            break
    return info


def _index_pdf_streams(content: bytes) -> Tuple[List[Tuple[Optional[int], bytes]], _PdfObjects]:
    """ONE decompression pass that yields both the streams in document order
    and the object index the font association needs.

    Doing this twice would mean inflating every stream twice -- 425 object
    streams and 5.3 MB of them in census p60-280 alone, and CPU-bound work is
    exactly what this module runs inside ``execute_bounded``.
    """
    objects = _PdfObjects()
    matches = list(_STREAM_RE.finditer(content))
    spans = [(match.start(), match.end()) for match in matches]

    headers: List[Tuple[int, int]] = []
    span_index = 0
    for header in _OBJ_HEADER_RE.finditer(content):
        position = header.start()
        while span_index < len(spans) and spans[span_index][1] <= position:
            span_index += 1
        if span_index < len(spans) and spans[span_index][0] <= position:
            # `N 0 obj` occurring inside binary stream data is not an object.
            continue
        headers.append((position, int(header.group(1))))
        start = header.end()
        stop = min(start + _MAX_OBJECT_DICT_BYTES, len(content))
        stops = [at for at in (content.find(b"stream", start, stop), content.find(b"endobj", start, stop)) if at >= 0]
        objects.add_dict(int(header.group(1)), content, start, min(stops) if stops else stop)

    starts = [position for position, _ in headers]
    ordered: List[Tuple[Optional[int], bytes]] = []
    for match in matches:
        dict_bytes, stream_bytes = match.group(1), match.group(2)
        if b"/FlateDecode" in dict_bytes:
            stream_bytes = _inflate(stream_bytes)
            if not stream_bytes:
                continue
        at = bisect.bisect_right(starts, match.start()) - 1
        number = headers[at][1] if at >= 0 else None
        ordered.append((number, stream_bytes))
        if number is not None:
            objects.streams[number] = stream_bytes
            # What the stream IS, taken from its own dictionary while that
            # dictionary is in hand -- the object index never sees it.
            if _FORM_XOBJECT_RE.search(dict_bytes):
                objects.form_streams.add(number)
            if _FONT_PROGRAM_DICT_RE.search(dict_bytes) or stream_bytes[:4] in _FONT_PROGRAM_MAGIC:
                objects.font_programs.add(number)
        if b"/ObjStm" in dict_bytes:
            _expand_object_stream(dict_bytes, stream_bytes, objects)
    return ordered, objects


#: ``/FT`` is the field type and it is INHERITABLE -- a terminal widget often
#: carries none and takes its parent's.
_PDF_FIELD_TYPES = {
    "Tx": "text",
    "Btn": "button",
    "Ch": "choice",
    "Sig": "signature",
}
_FT_RE = re.compile(rb"/FT\s*/([A-Za-z]{1,8})")
_SUB_FILTER_RE = re.compile(rb"/SubFilter\s*/([A-Za-z0-9.\-_]{1,64})")
_SIG_FLAGS_RE = re.compile(rb"/SigFlags\s+(\d{1,9})")
#: ``/Perms << /UR3 << /ByteRange ... >> >>`` -- Adobe's Reader-extensions
#: (usage-rights) signature. It signs the FORM DESIGN, not the content, so it
#: must never answer "was this document signed".
_USAGE_RIGHTS_RE = re.compile(rb"/Perms\s*<<[^>]{0,200}?/UR3?\s*<<")


def _pdf_dict_entry(body: bytes, key: bytes) -> Optional[Tuple[str, Any]]:
    """One dictionary entry as ``(kind, value)`` -- or ``None`` when absent.

    ``None`` (key absent) and ``("string", "")`` (``/V()``) are different
    answers to "what was filled in here": nothing, versus deliberately nothing.
    Collapsing them would make an empty form indistinguishable from an
    unanswered question.
    """
    pattern = re.compile(
        rb"/" + key + rb"\s*(?:"
        rb"(\((?:[^()\\]|\\.)*\))"          # 1: literal string
        rb"|<([0-9A-Fa-f\s]*)>"             # 2: hex string
        rb"|/([^\s/<>\[\]{}()%]{0,127})"    # 3: name
        rb"|(\d{1,9})\s+\d{1,5}\s+R"        # 4: indirect reference
        rb")",
        re.DOTALL,
    )
    match = pattern.search(body)
    if match is None:
        return None
    if match.group(1) is not None:
        # ``_decode_pdf_string`` takes the BODY; the capture carries the parens.
        return ("string", _decode_pdf_string(match.group(1)[1:-1]))
    if match.group(2) is not None:
        raw = _hex_bytes(b"<" + match.group(2) + b">")
        return ("string", _utf16be_text(raw) or raw.decode("latin-1"))
    if match.group(3) is not None:
        return ("name", match.group(3).decode("latin-1"))
    return ("ref", int(match.group(4)))


def _pdf_acroform(content: bytes, objects: _PdfObjects) -> Optional[bytes]:
    """The interactive-form dictionary, wherever the catalog happens to live.

    Looked up through ``/Type /Catalog`` first: in every PDF 1.5+ file in the
    corpus the catalog sits inside a compressed ``/ObjStm``, so a raw scan of
    the file bytes finds neither it nor the ``/AcroForm`` reference in it. The
    raw scan stays as the fallback for the older, uncompressed layout.
    """
    for buffer, start, stop in objects.dicts.values():
        if buffer.find(b"/AcroForm", start, stop) < 0:
            continue
        body = buffer[start:stop]
        if re.search(rb"/Type\s*/Catalog(?![a-zA-Z])", body) is None:
            continue
        form = _resolve_dict(body, b"AcroForm", objects)
        if form is not None:
            return form
    reference = re.search(rb"/AcroForm\s+(\d{1,9})\s+\d{1,5}\s+R", content)
    if reference is not None:
        return objects.body(int(reference.group(1)))
    inline = re.search(rb"/AcroForm\s*<<", content)
    if inline is not None:
        return _balanced_dict(content, inline.end() - 2)
    return None


def _pdf_signature_record(
    field_name: str, signature_body: bytes
) -> Dict[str, Any]:
    """One ``/Type /Sig`` dictionary, described but explicitly NOT judged.

    Hydra can read that a signature is attached and who it names. It cannot
    validate a PKCS#7 chain, so ``verified`` is a hard ``False`` and the reason
    travels with it -- "signed" read as "verified" is precisely the confident
    wrong answer this document class invites.
    """
    record: Dict[str, Any] = {
        "field": field_name,
        "verified": False,
        "verification": "not_attempted",
    }
    sub_filter = _SUB_FILTER_RE.search(signature_body)
    if sub_filter is not None:
        record["sub_filter"] = sub_filter.group(1).decode("latin-1")
    for key, label in ((b"Name", "signer"), (b"Reason", "reason"),
                       (b"Location", "location"), (b"M", "signed_at")):
        entry = _pdf_dict_entry(signature_body, key)
        if entry is not None and entry[0] == "string" and entry[1]:
            record[label] = entry[1]
    return record


def _pdf_form_and_signatures(content: bytes, objects: _PdfObjects) -> Dict[str, Any]:
    """DOC-07 + DOC-11: the values filled into a PDF's fields, and whether it
    carries a signature.

    NEITHER is in any content stream. A filled field's text lives in the field
    dictionary's ``/V`` and is drawn from a separate appearance stream, so a
    parser that reads only page content -- which is every parser this module had
    -- sees a filled tax form as a blank one. There is no more direct route to a
    wrong answer than that.
    """
    form = _pdf_acroform(content, objects)
    info: Dict[str, Any] = {
        "form_fields": [],
        "form_field_count": 0,
        "filled_form_field_count": 0,
        "signatures": [],
        "signature_present": False,
        "signature_verification": "not_attempted",
        "usage_rights_signature": bool(_USAGE_RIGHTS_RE.search(content)),
    }
    if form is None:
        return info

    fields: List[Dict[str, Any]] = []
    signatures: List[Dict[str, Any]] = []
    seen: set = set()

    def walk(number: int, prefix: str, inherited_type: Optional[str], depth: int) -> None:
        if depth > MAX_FIELD_TREE_DEPTH or number in seen:
            return
        if len(fields) >= MAX_FORM_FIELDS:
            return
        seen.add(number)
        body = objects.body(number)
        if body is None:
            return
        partial = _pdf_dict_entry(body, b"T")
        name = partial[1] if partial is not None and partial[0] == "string" else ""
        # A field's real name is the dotted path from the form root; two
        # different sections routinely both call their field "date".
        qualified = f"{prefix}.{name}" if prefix and name else (name or prefix)
        type_match = _FT_RE.search(body)
        field_type = (
            _PDF_FIELD_TYPES.get(type_match.group(1).decode("latin-1"), "unknown")
            if type_match is not None
            else inherited_type
        )

        kids = _referenced_objects(body, b"Kids")
        # A kid with no /T of its own is a WIDGET -- one on-page appearance of
        # this same field, not a field in its own right. Counting widgets as
        # fields turns a 44-field form into a 90-field one.
        named_kids = [
            kid
            for kid in kids
            if (lambda kid_body: kid_body is not None
                and _pdf_dict_entry(kid_body, b"T") is not None)(objects.body(kid))
        ]
        if named_kids:
            for kid in named_kids:
                walk(kid, qualified, field_type, depth + 1)
            return

        value = _pdf_dict_entry(body, b"V")
        if field_type == "signature":
            if len(signatures) >= MAX_SIGNATURES:
                return
            if value is not None and value[0] == "ref":
                signature_body = objects.body(value[1])
                if signature_body is not None and re.search(
                    rb"/Type\s*/Sig(?![a-zA-Z])|/ByteRange", signature_body
                ):
                    signatures.append(
                        _pdf_signature_record(qualified, signature_body)
                    )
            return

        record: Dict[str, Any] = {
            "name": qualified,
            "type": field_type or "unknown",
            "value": None,
        }
        if value is not None:
            # An indirect /V is a stream (a long text field); its bytes are not
            # a value this parser can honestly render, so it says so.
            record["value"] = value[1] if value[0] != "ref" else None
        label = _pdf_dict_entry(body, b"TU")
        if label is not None and label[0] == "string" and label[1]:
            record["label"] = label[1]
        fields.append(record)

    for number in _referenced_objects(form, b"Fields"):
        walk(number, "", None, 0)

    info["form_fields"] = fields
    info["form_field_count"] = len(fields)
    info["filled_form_field_count"] = sum(
        1 for field in fields if isinstance(field["value"], str) and field["value"].strip()
    )
    info["signatures"] = signatures
    info["signature_present"] = bool(signatures)
    flags = _SIG_FLAGS_RE.search(form)
    if flags is not None:
        # Bit 1 of /SigFlags is "this document contains at least one signature".
        # Reported as its own fact: a form CLAIMING a signature while carrying
        # no readable one is exactly the discrepancy a reader should see.
        info["signature_flag_declared"] = bool(int(flags.group(1)) & 1)
    return info


def _pdf_form_section(info: Dict[str, Any]) -> Optional[str]:
    """The filled values and signatures rendered INTO the readable text.

    Structure alone is a side channel: everything downstream -- the printable
    guard, extraction, the driver's own reading -- works on the markdown. A
    value only reachable through ``result.structure`` is a value the run does
    not have.
    """
    lines: List[str] = []
    filled = [
        field
        for field in info.get("form_fields", [])
        if isinstance(field.get("value"), str) and field["value"].strip()
    ]
    if filled:
        lines.append("## Form fields")
        for field in filled:
            label = field.get("label") or field["name"]
            lines.append(f"- {label}: {field['value']}")
    for signature in info.get("signatures", []):
        lines.append("## Digital signature")
        signer = signature.get("signer") or "(unnamed)"
        lines.append(
            f"- signed by {signer} (field {signature['field']}); "
            "signature presence read from the file, certificate NOT verified"
        )
    return "\n".join(lines) if lines else None


def _convert_pdf_core_local(content: bytes) -> _CoreExtraction:
    page_count = len(_PAGE_RE.findall(content))
    texts = []
    links: List[str] = []
    seen_links: set = set()
    _collect_uri_annotations(content, links, seen_links)
    ordered, objects = _index_pdf_streams(content)
    fonts_by_stream, mapped_fonts = _content_stream_fonts(objects)
    for number, stream_bytes in ordered:
        # Same inflate the text pass already paid for -- the annotations ride
        # along rather than costing a second decompression of the whole file.
        # A link annotation IS a link wherever the producer parked it, so this
        # runs over every stream; only the TEXT path is narrowed below.
        _collect_uri_annotations(stream_bytes, links, seen_links)
        if not objects.draws_on_a_page(number):
            continue
        text = _extract_text_from_content_stream(
            stream_bytes, fonts_by_stream.get(number) if number is not None else None
        )
        if text:
            texts.append(text)
    full_text = "\n\n".join(texts).strip()

    if page_count > 0:
        low_density = (len(full_text) / page_count) < _LOW_TEXT_DENSITY_CHARS_PER_PAGE
    else:
        low_density = not full_text

    # XMP first, then /Info overrides it: an uncompressed /Info dictionary is
    # unambiguous, where the XMP packet had to be chosen between candidates.
    info = _xmp_document_info(content, full_text)
    info.update(_pdf_document_info(content))
    if links:
        info["links"] = links
    if mapped_fonts:
        # Never silent about HOW the text was read: a document whose letters
        # came out of a /ToUnicode map was decoded, not merely copied.
        info["cmap_fonts"] = mapped_fonts
    form_info = _pdf_form_and_signatures(content, objects)
    info.update(form_info)
    section = _pdf_form_section(form_info)
    # `low_text_density` is deliberately NOT suppressed when only the form
    # section carried content: the PAGES really are sparse, and that is what
    # keeps a SCANNED form eligible for the OCR sub-rung. The markdown is
    # non-empty either way, so the ladder still serves the read.
    markdown = f"{full_text}\n\n{section}".strip() if section else None
    return _CoreExtraction(
        text=full_text,
        page_count=page_count or None,
        low_text_density=low_density,
        info=info,
        markdown=markdown,
    )


# ---------------------------------------------------------------------------
# DOCX: zip + word/document.xml text extraction (stdlib zipfile + ElementTree
# only -- no python-docx dependency).
# ---------------------------------------------------------------------------


def _ooxml_core_properties(archive: zipfile.ZipFile) -> Dict[str, Any]:
    """Title/author/date from ``docProps/core.xml``, shared by DOCX and XLSX.

    The zip is already open, so there is no reason for a document to answer
    "who wrote this, and when" only when it happens to be a PDF.
    """
    try:
        root = ET.fromstring(archive.read("docProps/core.xml"))
    except (KeyError, ET.ParseError):
        return {}
    wanted = {"title": "title", "creator": "author", "created": "created"}
    info: Dict[str, Any] = {}
    for node in root.iter():
        local = node.tag.rsplit("}", 1)[-1]
        key = wanted.get(local)
        if key is not None and node.text and node.text.strip():
            info.setdefault(key, node.text.strip())
    return info


def _ooxml_extended_properties(archive: zipfile.ZipFile) -> Dict[str, Any]:
    """Counts from ``docProps/app.xml``: pages, words, paragraphs.

    NOTHING in ``word/document.xml`` paginates -- page breaks are a rendering
    decision made by the layout engine -- so the count the authoring
    application wrote when it last saved is the only honest answer to "how many
    pages is this". Reporting it beats both a guess and a flat ``None``; a
    document no application has ever saved carries no ``<Pages>`` and this
    correctly says nothing.
    """
    try:
        root = ET.fromstring(archive.read("docProps/app.xml"))
    except (KeyError, ET.ParseError):
        return {}
    wanted = {"Pages": "page_count", "Words": "word_count", "Paragraphs": "paragraph_count"}
    info: Dict[str, Any] = {}
    for node in root.iter():
        key = wanted.get(node.tag.rsplit("}", 1)[-1])
        text = (node.text or "").strip()
        if key is not None and text.isdigit():
            info.setdefault(key, int(text))
    return info


#: ``<w:name w:val="heading 1"/>`` -- and the style ids ("Heading1") that a
#: producer omitting styles.xml leaves behind.
_HEADING_NAME_RE = re.compile(r"^heading\s*([1-9])$", re.IGNORECASE)


def _docx_heading_styles(archive: zipfile.ZipFile) -> Dict[str, int]:
    """Map a paragraph style id to its heading level via ``word/styles.xml``.

    The style ID is whatever the authoring tool chose -- ``Heading1`` in an
    English Word, ``berschrift1`` in a German one, ``Ttulo1`` in Spanish --
    while ``<w:name w:val="heading 1"/>`` is the BUILT-IN name and is identical
    in every locale. Reading the name is the mechanism; matching the id is only
    the fallback for a document that ships no styles part.
    """
    try:
        root = ET.fromstring(archive.read("word/styles.xml"))
    except (KeyError, ET.ParseError):
        return {}
    levels: Dict[str, int] = {}
    for style in root.iter():
        if not style.tag.endswith("}style"):
            continue
        style_id = _local_attr(style, "styleId")
        if not style_id:
            continue
        for child in style:
            if not child.tag.endswith("}name"):
                continue
            matched = _HEADING_NAME_RE.match((_local_attr(child, "val") or "").strip())
            if matched is not None:
                levels[style_id] = int(matched.group(1))
    return levels


def _docx_heading_level(para: ET.Element, heading_styles: Dict[str, int]) -> Optional[int]:
    """The heading level of one ``<w:p>``, or ``None`` for body text."""
    properties = next((child for child in para if child.tag.endswith("}pPr")), None)
    if properties is None:
        return None
    for child in properties:
        if child.tag.endswith("}pStyle"):
            value = (_local_attr(child, "val") or "").strip()
            if not value:
                continue
            level = heading_styles.get(value)
            if level is not None:
                return level
            matched = _HEADING_NAME_RE.match(value)
            if matched is not None:
                return int(matched.group(1))
        elif child.tag.endswith("}outlineLvl"):
            # A directly-formatted heading carries no style at all; Word still
            # records its outline level here, and that is what the navigation
            # pane reads.
            value = (_local_attr(child, "val") or "").strip()
            if value.isdigit() and 0 <= int(value) <= 8:
                return int(value) + 1
    return None


def _element_text(node: ET.Element, *, local_names: Tuple[str, ...] = ("t",)) -> str:
    """Concatenate the text-carrying descendants of *node*.

    Word splits one sentence across as many ``<w:t>`` runs as it has formatting
    changes, so nothing shorter than a join over the subtree is a sentence.
    """
    return "".join(
        child.text or ""
        for child in node.iter()
        if child.tag.rsplit("}", 1)[-1] in local_names and child.text
    )


def _docx_tracked_changes(root: ET.Element) -> List[Dict[str, Any]]:
    """DOC-25: every ``w:ins``/``w:del`` with its author, date and text.

    A document under review read EXACTLY like a clean one before this: the
    insertions were silently accepted (their text is ordinary ``w:t``) and the
    deletions silently vanished (their text is ``w:delText``, which nothing
    collected). Either way the reader was shown one draft and told nothing about
    the other, which is the whole question "what changed?" asks.
    """
    changes: List[Dict[str, Any]] = []
    for node in root.iter():
        local = node.tag.rsplit("}", 1)[-1]
        if local not in ("ins", "del"):
            continue
        if len(changes) >= MAX_TRACKED_CHANGES:
            break
        author = _local_attr(node, "author")
        # A revision mark inside w:rPr/w:pPr records that the PARAGRAPH MARK
        # itself was inserted or deleted; it carries no text and is still a
        # change. `w:ins` also names a numbering-change element in some
        # producers, which carries neither -- an author is what tells them apart.
        if author is None and _local_attr(node, "date") is None:
            continue
        record: Dict[str, Any] = {
            "kind": "insertion" if local == "ins" else "deletion",
            "author": author or "",
            "date": _local_attr(node, "date") or "",
            "text": _element_text(node, local_names=("t", "delText")),
        }
        changes.append(record)
    return changes


def _docx_comments(archive: zipfile.ZipFile) -> List[Dict[str, Any]]:
    """DOC-25's other half: ``word/comments.xml``."""
    try:
        root = ET.fromstring(archive.read("word/comments.xml"))
    except (KeyError, ET.ParseError):
        return []
    comments: List[Dict[str, Any]] = []
    for node in root.iter():
        if not node.tag.endswith("}comment"):
            continue
        if len(comments) >= MAX_COMMENTS:
            break
        # A comment is paragraphs, not runs. Joining every ``w:t`` in it gives
        # "This is the first lineThis is the second line" -- two sentences
        # welded into one that neither reviewer wrote.
        paragraphs = [
            _element_text(paragraph).strip()
            for paragraph in node.iter()
            if paragraph.tag.endswith("}p")
        ]
        text = "\n".join(part for part in paragraphs if part) or _element_text(node).strip()
        comments.append(
            {
                "id": _local_attr(node, "id") or "",
                "author": _local_attr(node, "author") or "",
                "date": _local_attr(node, "date") or "",
                "text": text,
            }
        )
    return comments


#: Fallback only. ``[Content_Types].xml`` is the file's OWN statement of what
#: each extension holds and is read first; this covers the producer that omits
#: a Default entry for a part it nonetheless shipped.
_IMAGE_CONTENT_TYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "gif": "image/gif", "bmp": "image/bmp", "tif": "image/tiff",
    "tiff": "image/tiff", "svg": "image/svg+xml", "webp": "image/webp",
    "emf": "image/x-emf", "wmf": "image/x-wmf", "pict": "image/pict",
}


def _ooxml_default_content_types(archive: zipfile.ZipFile) -> Dict[str, str]:
    try:
        root = ET.fromstring(archive.read("[Content_Types].xml"))
    except (KeyError, ET.ParseError):
        return {}
    defaults: Dict[str, str] = {}
    for node in root.iter():
        if not node.tag.endswith("}Default"):
            continue
        extension = (_local_attr(node, "Extension") or "").lower()
        content_type = _local_attr(node, "ContentType") or ""
        if extension and content_type:
            defaults[extension] = content_type
    return defaults


def _ooxml_relationships(archive: zipfile.ZipFile, part: str) -> Dict[str, str]:
    """``relId -> zip part`` for one part's ``_rels`` companion."""
    folder, _, name = part.rpartition("/")
    rels_part = f"{folder}/_rels/{name}.rels" if folder else f"_rels/{name}.rels"
    try:
        root = ET.fromstring(archive.read(rels_part))
    except (KeyError, ET.ParseError):
        return {}
    base = folder or ""
    targets: Dict[str, str] = {}
    for node in root.iter():
        if not node.tag.endswith("}Relationship"):
            continue
        rel_id = _local_attr(node, "Id")
        target = (_local_attr(node, "Target") or "").replace("\\", "/").strip()
        if not rel_id or not target or "://" in target:
            continue
        if target.startswith("/"):
            targets[rel_id] = target.lstrip("/")
        else:
            targets[rel_id] = posixpath.normpath(
                posixpath.join(base, target) if base else target
            )
    return targets


def _docx_image_descriptions(root: ET.Element) -> Dict[str, str]:
    """``relId -> alt text``, from the drawing that embeds each picture.

    The alt text is the only statement in the file about what a picture SHOWS,
    which is the difference between "there are five images" and an answer.
    Both anchoring forms are read: DrawingML (``wp:docPr`` + ``a:blip``) and the
    older VML (``v:shape@alt`` + ``v:imagedata``), because Word still emits VML
    for metafiles -- four of the five pictures in the live fixture.
    """
    descriptions: Dict[str, str] = {}
    for anchor in root.iter():
        if anchor.tag.rsplit("}", 1)[-1] not in ("drawing", "pict", "object"):
            continue
        description = ""
        relation = ""
        for node in anchor.iter():
            local = node.tag.rsplit("}", 1)[-1]
            if local == "docPr":
                description = (
                    _local_attr(node, "descr") or _local_attr(node, "name") or description
                )
            elif local == "shape":
                description = node.get("alt") or description
            elif local in ("blip", "imagedata"):
                relation = (
                    _local_attr(node, "embed") or _local_attr(node, "id") or relation
                )
        if relation and description:
            descriptions.setdefault(relation, description)
    return descriptions


def _ooxml_embedded_images(
    archive: zipfile.ZipFile,
    media_prefix: str,
    descriptions_by_part: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """DOC-26: every image part, with its type, size and alt text.

    Bytes are deliberately NOT inlined. This module returns text; a base64 blob
    of a 87 KB metafile would be neither readable nor useful, and would sail
    past the printable guard as content. What an agent can act on is that the
    picture exists, what it is, and what it is captioned.
    """
    images: List[Dict[str, Any]] = []
    defaults = _ooxml_default_content_types(archive)
    for part in _natural_sorted(
        name for name in archive.namelist() if name.startswith(media_prefix)
    ):
        info = archive.getinfo(part)
        if info.is_dir():
            continue
        if len(images) >= MAX_EMBEDDED_IMAGES:
            break
        extension = part.rsplit(".", 1)[-1].lower() if "." in part else ""
        images.append(
            {
                "part": part,
                "content_type": defaults.get(extension)
                or _IMAGE_CONTENT_TYPES.get(extension, "application/octet-stream"),
                "bytes": int(info.file_size),
                "description": (descriptions_by_part or {}).get(part, ""),
            }
        )
    return images


def _convert_docx_core_local(content: bytes) -> _CoreExtraction:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            xml_bytes = archive.read("word/document.xml")
            core_info = _ooxml_core_properties(archive)
            core_info.update(_ooxml_extended_properties(archive))
            heading_styles = _docx_heading_styles(archive)
            comments = _docx_comments(archive)
            relationships = _ooxml_relationships(archive, "word/document.xml")
            body_root = ET.fromstring(xml_bytes)
            descriptions_by_part = {
                relationships[relation]: description
                for relation, description in _docx_image_descriptions(body_root).items()
                if relation in relationships
            }
            images = _ooxml_embedded_images(archive, "word/media/", descriptions_by_part)
    except (zipfile.BadZipFile, KeyError) as exc:
        raise UnsupportedDocumentType(f"not a valid DOCX: {exc}") from exc

    root = body_root
    tracked_changes = _docx_tracked_changes(root)
    paragraphs: List[str] = []
    rendered: List[str] = []
    outline: List[Dict[str, Any]] = []
    for para in root.iter():
        if not para.tag.endswith("}p"):
            continue
        runs = [node.text for node in para.iter() if node.tag.endswith("}t") and node.text]
        line = "".join(runs)
        if not line.strip():
            continue
        paragraphs.append(line)
        level = _docx_heading_level(para, heading_styles)
        if level is None:
            rendered.append(line)
            continue
        # Markdown has exactly six heading levels; Word has nine. Clamping is
        # the honest rendering -- the true depth stays in ``outline``.
        rendered.append("#" * min(level, 6) + " " + line.strip())
        if len(outline) < MAX_OUTLINE_ENTRIES:
            outline.append({"level": level, "text": line.strip()})

    full_text = "\n".join(paragraphs).strip()
    page_count = core_info.pop("page_count", None)
    if outline:
        core_info["outline"] = outline
    core_info["tracked_changes"] = tracked_changes
    core_info["tracked_change_count"] = len(tracked_changes)
    core_info["comments"] = comments
    core_info["comment_count"] = len(comments)
    core_info["images"] = images
    core_info["image_count"] = len(images)
    rendered.extend(_docx_review_section(tracked_changes, comments))
    body = "\n".join(rendered).strip()
    return _CoreExtraction(
        text=full_text,
        page_count=page_count,
        # MEASURED LIVE: comment.docx is a real document whose entire content is
        # one comment and whose w:body is empty. The ladder declines an empty
        # extraction -- correctly, an empty read is a failed read -- so until
        # the appendix below existed, "what are the comments on this" was
        # answered by refusing to read the file at all.
        low_text_density=not (full_text or body),
        info=core_info,
        markdown=body or None,
    )


def _docx_review_section(
    tracked_changes: List[Dict[str, Any]], comments: List[Dict[str, Any]]
) -> List[str]:
    """Review metadata rendered INTO the text, and fenced off from the prose.

    Two failures are avoided at once. A comment or a deleted phrase spliced into
    the body becomes a sentence nobody wrote, quotable as the document's own
    claim -- so it goes below a heading that says what it is. But left in
    ``structure`` alone it is unreachable: everything downstream reads the
    markdown, and a document whose only content IS its comments is then not read
    at all.

    Tracked changes are SUMMARISED rather than listed: the full record (deleted
    text included) stays in ``structure``, and inlining 36 of them would push
    the document itself out of any capped rendering.
    """
    lines: List[str] = []
    if tracked_changes:
        insertions = sum(1 for change in tracked_changes if change["kind"] == "insertion")
        authors = sorted({change["author"] for change in tracked_changes if change["author"]})
        lines.append("## Tracked changes")
        lines.append(
            f"{len(tracked_changes)} tracked change(s) by "
            f"{', '.join(authors) or 'an unnamed author'}: "
            f"{insertions} insertion(s), {len(tracked_changes) - insertions} deletion(s). "
            "The text above is the accepted version; the deleted text is recorded "
            "separately and deliberately not shown as prose."
        )
    if comments:
        lines.append("## Comments")
        for comment in comments:
            who = comment["author"] or "an unnamed reviewer"
            when = f" on {comment['date']}" if comment["date"] else ""
            text = comment["text"].replace("\n", " / ")
            lines.append(f"- {who}{when}: {text}")
    return lines


# ---------------------------------------------------------------------------
# XLSX: zip + sharedStrings.xml/sheetN.xml text extraction.
# ---------------------------------------------------------------------------


#: The number-format ids Excel reserves; a workbook only writes a ``<numFmt>``
#: entry for its CUSTOM ones, so the built-ins have to be known here or every
#: ordinary ``mm-dd-yy`` date looks like a plain number.
_XLSX_BUILTIN_NUMBER_FORMATS = {
    14: "mm-dd-yy",
    15: "d-mmm-yy",
    16: "d-mmm",
    17: "mmm-yy",
    18: "h:mm AM/PM",
    19: "h:mm:ss AM/PM",
    20: "h:mm",
    21: "h:mm:ss",
    22: "m/d/yy h:mm",
    45: "mm:ss",
    46: "[h]:mm:ss",
    47: "mmss.0",
}
#: Quoted literals, escaped characters and bracketed sections of a format code
#: are decoration, not date fields: ``"$"#,##0`` is money and ``0.0" days"``
#: is a duration, and both carry letters that would otherwise read as a date.
_FORMAT_LITERAL_RE = re.compile(r'"[^"]*"|\\.|\[[^\]]*\]')
#: 9999-12-31 in the 1900 serial system. Past it there is no date to name.
_MAX_EXCEL_SERIAL = 2958465.9999999


@dataclass(frozen=True)
class _NumberFormat:
    has_date: bool
    has_time: bool


def _classify_number_format(code: str) -> Optional[_NumberFormat]:
    """Whether a format code renders a date, a time, both, or neither."""
    stripped = _FORMAT_LITERAL_RE.sub("", code).lower()
    has_time = "h" in stripped or "s" in stripped
    # ``m`` is minutes next to an ``h`` and months everywhere else, which is
    # exactly how Excel itself disambiguates it.
    has_date = "y" in stripped or "d" in stripped or ("m" in stripped and not has_time)
    if not has_date and not has_time:
        return None
    return _NumberFormat(has_date=has_date, has_time=has_time)


def _xlsx_number_formats(archive: zipfile.ZipFile) -> List[Optional[_NumberFormat]]:
    """``cellXfs`` index -> date classification (``None`` = not a date).

    A cell's ``s`` attribute indexes this list. Without it a date is a bare
    number: 41640 rather than 2014-01-01, which is a value nobody asked for
    and nobody can read.
    """
    try:
        root = ET.fromstring(archive.read("xl/styles.xml"))
    except (KeyError, ET.ParseError):
        return []
    custom: Dict[int, str] = {}
    for node in root.iter():
        if not node.tag.endswith("}numFmt"):
            continue
        raw_id = _local_attr(node, "numFmtId")
        code = _local_attr(node, "formatCode")
        if raw_id is not None and raw_id.isdigit() and code is not None:
            custom[int(raw_id)] = code
    cell_xfs = next((n for n in root.iter() if n.tag.endswith("}cellXfs")), None)
    if cell_xfs is None:
        return []
    formats: List[Optional[_NumberFormat]] = []
    for xf in cell_xfs:
        if not xf.tag.endswith("}xf"):
            continue
        raw_id = _local_attr(xf, "numFmtId") or "0"
        format_id = int(raw_id) if raw_id.isdigit() else 0
        code = custom.get(format_id) or _XLSX_BUILTIN_NUMBER_FORMATS.get(format_id)
        formats.append(_classify_number_format(code) if code else None)
    return formats


def _xlsx_uses_1904_epoch(archive: zipfile.ZipFile) -> bool:
    """Workbooks written by Excel for Mac count days from 1904, not 1900.
    Reading the wrong epoch is a four-year error stated with full confidence.
    """
    try:
        root = ET.fromstring(archive.read("xl/workbook.xml"))
    except (KeyError, ET.ParseError):
        return False
    for node in root.iter():
        if node.tag.endswith("}workbookPr"):
            value = (_local_attr(node, "date1904") or "").strip().lower()
            return value in {"1", "true"}
    return False


def _excel_serial_to_text(value: str, number_format: _NumberFormat, *, date1904: bool) -> Optional[str]:
    """Render an Excel date serial as an ISO date/time, or ``None``.

    The 1900 system carries Lotus's deliberate bug -- it believes 1900 was a
    leap year -- so serials from 61 up are offset from 1899-12-30 while 1..59
    are offset from 1899-12-31, and serial 60 names 1900-02-29, a day that
    never existed. Outside the representable range, on that impossible day, or
    for a value that is not a number at all, the RAW cell is served: a style
    claiming "date" does not make a number one.
    """
    try:
        serial = float(value)
    except (TypeError, ValueError):
        return None
    if not 0.0 <= serial <= _MAX_EXCEL_SERIAL:
        return None
    whole = int(serial)
    if date1904:
        day = datetime.date(1904, 1, 1) + datetime.timedelta(days=whole)
    elif whole == 60:
        return None
    elif whole < 60:
        if number_format.has_date and serial < 1.0:
            return None  # serial 0 is Excel's non-existent "1900-01-00"
        day = datetime.date(1899, 12, 31) + datetime.timedelta(days=whole)
    else:
        day = datetime.date(1899, 12, 30) + datetime.timedelta(days=whole)

    seconds = int(round((serial - whole) * 86400))
    if seconds >= 86400:  # a fraction that rounds up to the next midnight
        seconds = 0
        day += datetime.timedelta(days=1)
    clock = f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
    if number_format.has_date and number_format.has_time:
        return f"{day.isoformat()} {clock}"
    if number_format.has_date:
        return day.isoformat()
    return clock


#: What a formula cell serves when the writer cached no result AND the formula
#: text is not on this cell either (a shared formula's follower rows).
_UNEVALUATED_FORMULA = "[formula, no value stored]"


def _xlsx_cell_text(
    cell: ET.Element,
    shared: list[str],
    number_formats: "Optional[List[Optional[_NumberFormat]]]" = None,
    *,
    date1904: bool = False,
    stats: Optional[Dict[str, int]] = None,
) -> str:
    """Resolve one ``<c>`` to its displayed text.

    The cell's ``t`` attribute says how to read it, and only ``inlineStr``
    keeps its text inside the cell. ``s`` stores an INDEX into the shared table
    in ``<v>``; every other type (``n``/absent for numbers, ``str`` for a
    formula result, ``b``, ``e``) stores the value itself there. A parser that
    only collects ``<t>`` nodes therefore sees no numbers at all.

    Dates are numbers carrying a style: the ``s`` attribute indexes
    *number_formats*, and only a style that renders as a date turns the serial
    into a date. With no styles part parsed the serial is served as-is rather
    than guessed at.
    """
    kind = cell.get("t")
    if kind == "inlineStr":
        return "".join(
            node.text or "" for node in cell.iter() if node.tag.endswith("}t")
        ).strip()
    formula = next((node for node in cell if node.tag.endswith("}f")), None)
    if formula is not None and stats is not None:
        stats["formula_cell_count"] = stats.get("formula_cell_count", 0) + 1
    value = next((node.text for node in cell if node.tag.endswith("}v")), None)
    if value is None:
        if formula is None:
            return ""
        # DOC-31, THE MEASURED HALF. Excel caches every formula's result in
        # <v>; openpyxl, POI and every other writer that does not evaluate does
        # not. This returned "" for those, so a Total row lost its total while
        # the row around it still looked complete -- a wrong answer with no
        # marker on it. There is no computed value to serve and inventing one
        # would be worse, so the cell serves the formula it actually holds and
        # the count of such cells is disclosed alongside.
        if stats is not None:
            stats["uncached_formula_cell_count"] = (
                stats.get("uncached_formula_cell_count", 0) + 1
            )
        expression = (formula.text or "").strip()
        return f"={expression}" if expression else _UNEVALUATED_FORMULA
    if kind == "s":
        try:
            return shared[int(value)]
        except (ValueError, IndexError):
            return ""
    if kind in (None, "n") and number_formats:
        style = cell.get("s")
        if style is not None and style.isdigit() and int(style) < len(number_formats):
            number_format = number_formats[int(style)]
            if number_format is not None:
                rendered = _excel_serial_to_text(
                    value.strip(), number_format, date1904=date1904
                )
                if rendered is not None:
                    return rendered
    return value.strip()


def _resolve_ooxml_target(target: str) -> str:
    """Resolve a relationship Target to a zip part name."""
    cleaned = target.replace("\\", "/").strip()
    if cleaned.startswith("/"):
        return cleaned.lstrip("/")
    return posixpath.normpath(posixpath.join("xl", cleaned))


def _xlsx_sheet_parts(
    archive: zipfile.ZipFile, names: List[str]
) -> List[Tuple[Optional[str], str]]:
    """``(tab name, zip part)`` for every worksheet, in WORKBOOK order.

    Sorting the zip's part names -- which is what this did -- is wrong twice
    over. Part names are arbitrary (``sheet1.xml`` need not be the first tab),
    and a lexical sort puts ``sheet10.xml`` between ``sheet1.xml`` and
    ``sheet2.xml``, so from ten tabs on the workbook came back shuffled with
    no marker saying so. ``xl/workbook.xml`` lists the tabs in the order the
    user sees them and names them; its ``r:id`` resolves through the rels part
    to the actual file. A workbook missing either part falls back to a NATURAL
    sort of the worksheet files, which at least keeps ``sheet2`` before
    ``sheet10``, and reports no names rather than inventing them.
    """
    targets: Dict[str, str] = {}
    try:
        rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    except (KeyError, ET.ParseError):
        rels = None
    if rels is not None:
        for node in rels.iter():
            if not node.tag.endswith("}Relationship"):
                continue
            rel_id = _local_attr(node, "Id")
            target = _local_attr(node, "Target")
            if rel_id and target:
                targets[rel_id] = _resolve_ooxml_target(target)

    ordered: List[Tuple[Optional[str], str]] = []
    try:
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
    except (KeyError, ET.ParseError):
        workbook = None
    if workbook is not None:
        for node in workbook.iter():
            if not node.tag.endswith("}sheet"):
                continue
            part = targets.get(_local_attr(node, "id") or "")
            if part and part in names:
                ordered.append((_local_attr(node, "name"), part))

    placed = {part for _name, part in ordered}
    for part in _natural_sorted(
        name
        for name in names
        if name.startswith("xl/worksheets/") and name.endswith(".xml")
    ):
        if part not in placed:
            ordered.append((None, part))
    return ordered


def _convert_xlsx_core_local(content: bytes) -> _CoreExtraction:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = archive.namelist()
            if "xl/sharedStrings.xml" not in names and not any(
                name.startswith("xl/worksheets/") for name in names
            ):
                raise UnsupportedDocumentType("not a valid XLSX: no worksheet parts found")

            # The shared table is a workbook-wide DICTIONARY, not content: it is
            # resolved per cell below, never emitted wholesale, so a string
            # belonging to no cell never reaches the extracted text.
            core_info = _ooxml_core_properties(archive)
            shared: list[str] = []
            if "xl/sharedStrings.xml" in names:
                shared_root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
                for si in shared_root:
                    if si.tag.endswith("}si"):
                        # Rich text splits one string across several runs.
                        shared.append(
                            "".join(
                                node.text or ""
                                for node in si.iter()
                                if node.tag.endswith("}t")
                            )
                        )

            number_formats = _xlsx_number_formats(archive)
            date1904 = _xlsx_uses_1904_epoch(archive)
            stats: Dict[str, int] = {
                "formula_cell_count": 0,
                "uncached_formula_cell_count": 0,
            }
            sheets = _xlsx_sheet_parts(archive, names)
            sheet_names = [name for name, _part in sheets if name]

            lines: list[str] = []
            rendered: list[str] = []
            for display_name, part in sheets:
                try:
                    sheet_root = ET.fromstring(archive.read(part))
                except (KeyError, ET.ParseError):
                    # One unreadable tab must not cost the other nine.
                    continue
                sheet_lines: list[str] = []
                for row in sheet_root.iter():
                    if not row.tag.endswith("}row"):
                        continue
                    cells = [
                        _xlsx_cell_text(
                            cell, shared, number_formats, date1904=date1904, stats=stats
                        )
                        for cell in row
                        if cell.tag.endswith("}c")
                    ]
                    while cells and not cells[-1]:
                        cells.pop()
                    if cells:
                        # One line per row keeps the label/value adjacency that
                        # makes a grid answerable at all.
                        sheet_lines.append(" | ".join(cells))
                if not sheet_lines:
                    continue
                if display_name:
                    # WITHOUT THIS BOUNDARY the tabs ran together: a Revenue row
                    # and a Headcount row arrived as consecutive lines with
                    # nothing saying which sheet either came from, so no value
                    # could be attributed to its tab.
                    rendered.append(f"## {display_name}")
                rendered.extend(sheet_lines)
                lines.extend(sheet_lines)
    except zipfile.BadZipFile as exc:
        raise UnsupportedDocumentType(f"not a valid XLSX: {exc}") from exc

    full_text = "\n".join(lines).strip()
    core_info["sheet_count"] = len(sheets)
    if sheet_names:
        core_info["sheet_names"] = sheet_names
    core_info.update(stats)
    return _CoreExtraction(
        text=full_text,
        page_count=None,
        low_text_density=not full_text,
        info=core_info,
        markdown="\n".join(rendered).strip() or None,
    )


# ---------------------------------------------------------------------------
# PPTX: the same zip reader over ppt/slides/*.xml (DOC-37).
# ---------------------------------------------------------------------------


_SLIDE_PART_RE = re.compile(r"^ppt/slides/slide\d+\.xml$")


def _drawingml_paragraphs(
    root: ET.Element, *, skip_placeholders: Tuple[str, ...] = ()
) -> List[str]:
    """One string per ``<a:p>``, skipping the shapes named in *skip_placeholders*.

    The placeholder types matter: ``sldNum``/``dt``/``ftr`` shapes hold the
    slide number, date and footer that the MASTER stamps on every slide. Read
    as body text they append a bare "3" to slide three's content, which is
    exactly the kind of stray number a later extraction will happily answer a
    "how many" question with.
    """
    lines: List[str] = []

    def visit(node: ET.Element) -> None:
        local = node.tag.rsplit("}", 1)[-1]
        if local == "sp" and skip_placeholders:
            for descendant in node.iter():
                if descendant.tag.rsplit("}", 1)[-1] != "ph":
                    continue
                if (descendant.get("type") or "") in skip_placeholders:
                    return
        if local == "p":
            text = _element_text(node).strip()
            if text:
                lines.append(text)
            return
        for child in node:
            visit(child)

    visit(root)
    return lines


def _pptx_slide_parts(archive: zipfile.ZipFile) -> List[str]:
    """Slide parts in PRESENTATION order.

    ``p:sldIdLst`` is the only statement in the file of what order the deck runs
    in; part names are arbitrary and a lexical sort of them puts slide10 second.
    A deck missing the list falls back to a NATURAL sort, which is at least
    monotonic, rather than to zip order, which is not.
    """
    names = archive.namelist()
    ordered: List[str] = []
    relationships = _ooxml_relationships(archive, "ppt/presentation.xml")
    try:
        presentation = ET.fromstring(archive.read("ppt/presentation.xml"))
    except (KeyError, ET.ParseError):
        presentation = None
    if presentation is not None:
        for node in presentation.iter():
            if not node.tag.endswith("}sldId"):
                continue
            part = relationships.get(_local_attr(node, "id") or "")
            if part and part in names and part not in ordered:
                ordered.append(part)
    for part in _natural_sorted(name for name in names if _SLIDE_PART_RE.match(name)):
        if part not in ordered:
            ordered.append(part)
    return ordered[:MAX_SLIDES]


def _convert_pptx_core_local(content: bytes) -> _CoreExtraction:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            slides = _pptx_slide_parts(archive)
            if not slides:
                raise UnsupportedDocumentType("not a valid PPTX: no slide parts found")
            core_info = _ooxml_core_properties(archive)
            core_info.update(_ooxml_extended_properties(archive))
            images = _ooxml_embedded_images(archive, "ppt/media/")

            lines: List[str] = []
            rendered: List[str] = []
            notes_by_slide: Dict[str, str] = {}
            for index, part in enumerate(slides, start=1):
                try:
                    slide_root = ET.fromstring(archive.read(part))
                except (KeyError, ET.ParseError):
                    # One unreadable slide must not cost the other twenty.
                    continue
                body = _drawingml_paragraphs(
                    slide_root, skip_placeholders=("sldNum", "dt", "ftr")
                )
                # WITHOUT THIS BOUNDARY every deck arrives as one undifferentiated
                # wall of bullets and no claim can be attributed to a slide.
                rendered.append(f"## Slide {index}")
                rendered.extend(body)
                lines.extend(body)

                notes_part = _ooxml_relationships(archive, part)
                notes = ""
                for target in notes_part.values():
                    if not target.startswith("ppt/notesSlides/"):
                        continue
                    try:
                        notes_root = ET.fromstring(archive.read(target))
                    except (KeyError, ET.ParseError):
                        continue
                    notes = "\n".join(
                        _drawingml_paragraphs(
                            notes_root, skip_placeholders=("sldNum", "dt", "ftr")
                        )
                    ).strip()
                    break
                if notes:
                    notes_by_slide[str(index)] = notes
                    # Speaker notes are what the deck does NOT say out loud, so
                    # they are marked as notes rather than merged into the body
                    # a reader would quote as the slide's claim.
                    rendered.append(f"> Notes (slide {index}): {notes}")
    except zipfile.BadZipFile as exc:
        raise UnsupportedDocumentType(f"not a valid PPTX: {exc}") from exc

    full_text = "\n".join(lines).strip()
    core_info.pop("page_count", None)
    core_info["slide_count"] = len(slides)
    if notes_by_slide:
        core_info["slide_notes"] = notes_by_slide
    core_info["images"] = images
    core_info["image_count"] = len(images)
    return _CoreExtraction(
        text=full_text,
        # A deck's pages ARE its slides, and every downstream consumer already
        # understands page_count.
        page_count=len(slides) or None,
        low_text_density=not full_text,
        info=core_info,
        markdown="\n".join(rendered).strip() or None,
    )


# ---------------------------------------------------------------------------
# ODF (.odt/.ods/.odp): zip + content.xml (DOC-38).
# ---------------------------------------------------------------------------


#: An annotation is a REVIEWER's remark, not the document's prose. ODF nests it
#: inside the paragraph it annotates, so a plain subtree join splices a comment
#: into the middle of a sentence and hands back a sentence nobody wrote.
_ODF_NON_BODY = frozenset({"annotation", "annotation-end", "note-body", "tracked-changes"})


def _odf_text(node: ET.Element) -> str:
    """The displayed text of one ODF block, tails included.

    ``<text:p>Hello <text:span>world</text:span> again</text:p>`` is three
    strings, and the third one is the span's TAIL -- collecting only element
    text drops every word that follows an inline format change.
    """
    parts: List[str] = []

    def visit(current: ET.Element) -> None:
        if current.tag.rsplit("}", 1)[-1] in _ODF_NON_BODY:
            return
        if current.text:
            parts.append(current.text)
        for child in current:
            visit(child)
            # The tail belongs to the PARENT's prose even when the child was
            # skipped, so it is appended outside the recursion.
            if child.tail:
                parts.append(child.tail)

    visit(node)
    return "".join(parts)


def _odf_mimetype(archive: zipfile.ZipFile) -> str:
    """The file's OWN statement of what it is.

    ODF requires the ``mimetype`` part to be stored first and uncompressed for
    exactly this reason, so a mislabelled download still identifies itself.
    ``META-INF/manifest.xml`` carries the same fact and is the fallback.
    """
    try:
        return archive.read("mimetype").decode("ascii", "ignore").strip().lower()
    except KeyError:
        pass
    try:
        root = ET.fromstring(archive.read("META-INF/manifest.xml"))
    except (KeyError, ET.ParseError):
        return ""
    for node in root.iter():
        if node.tag.endswith("}file-entry") and (_local_attr(node, "full-path") or "") == "/":
            return (_local_attr(node, "media-type") or "").strip().lower()
    return ""


def _odf_metadata(archive: zipfile.ZipFile) -> Dict[str, Any]:
    try:
        root = ET.fromstring(archive.read("meta.xml"))
    except (KeyError, ET.ParseError):
        return {}
    info: Dict[str, Any] = {}
    wanted = {
        "title": "title",
        "creator": "author",
        "initial-creator": "author",
        "creation-date": "created",
    }
    for node in root.iter():
        local = node.tag.rsplit("}", 1)[-1]
        key = wanted.get(local)
        if key is not None and node.text and node.text.strip():
            info.setdefault(key, node.text.strip())
        elif local == "document-statistic":
            pages = _local_attr(node, "page-count")
            if pages and pages.isdigit():
                info.setdefault("page_count", int(pages))
    return info


def _odf_cell_text(cell: ET.Element) -> str:
    """One ``<table:table-cell>`` as displayed text.

    A cell holds paragraphs, not a value attribute worth trusting: ODF also
    records ``office:value``, but that is the UNFORMATTED number, so reading it
    would turn every currency and date back into a bare float.
    """
    parts = [
        _odf_text(paragraph).strip()
        for paragraph in cell
        if paragraph.tag.rsplit("}", 1)[-1] in ("p", "h")
    ]
    return " ".join(part for part in parts if part).strip()


def _convert_odf_core_local(content: bytes) -> _CoreExtraction:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            mimetype = _odf_mimetype(archive)
            if "opendocument" not in mimetype and "content.xml" not in archive.namelist():
                raise UnsupportedDocumentType(
                    f"not a valid OpenDocument file: mimetype {mimetype!r}"
                )
            try:
                root = ET.fromstring(archive.read("content.xml"))
            except (KeyError, ET.ParseError) as exc:
                raise UnsupportedDocumentType(
                    f"not a valid OpenDocument file: {exc}"
                ) from exc
            core_info = _odf_metadata(archive)
            images = _ooxml_embedded_images(archive, "Pictures/")
    except zipfile.BadZipFile as exc:
        raise UnsupportedDocumentType(f"not a valid OpenDocument file: {exc}") from exc

    lines: List[str] = []
    rendered: List[str] = []
    outline: List[Dict[str, Any]] = []
    sheet_names: List[str] = []

    def visit(node: ET.Element) -> None:
        local = node.tag.rsplit("}", 1)[-1]
        if local == "table":
            name = _local_attr(node, "name")
            if name:
                sheet_names.append(name)
                # Same boundary the xlsx reader draws, for the same reason: a
                # value with no tab name attached cannot be attributed.
                rendered.append(f"## {name}")
            for row in node.iter():
                if not row.tag.endswith("}table-row"):
                    continue
                cells: List[str] = []
                for cell in row:
                    if not cell.tag.endswith("}table-cell"):
                        continue
                    text = _odf_cell_text(cell)
                    repeat = _local_attr(cell, "number-columns-repeated") or "1"
                    # A run of identical cells is stored once with a repeat
                    # count; expanding it is what keeps column N in column N.
                    count = int(repeat) if repeat.isdigit() else 1
                    cells.extend([text] * min(count, 1024))
                while cells and not cells[-1]:
                    cells.pop()
                if cells:
                    line = " | ".join(cells)
                    lines.append(line)
                    rendered.append(line)
            return
        if local in ("p", "h"):
            text = _odf_text(node).strip()
            if not text:
                return
            lines.append(text)
            level_text = _local_attr(node, "outline-level") or ""
            level = int(level_text) if local == "h" and level_text.isdigit() else 0
            if level:
                rendered.append("#" * min(level, 6) + " " + text)
                if len(outline) < MAX_OUTLINE_ENTRIES:
                    outline.append({"level": level, "text": text})
            else:
                rendered.append(text)
            return
        for child in node:
            visit(child)

    for body in root:
        if body.tag.endswith("}body"):
            visit(body)

    full_text = "\n".join(lines).strip()
    page_count = core_info.pop("page_count", None)
    if outline:
        core_info["outline"] = outline
    if sheet_names:
        core_info["sheet_names"] = sheet_names
        core_info["sheet_count"] = len(sheet_names)
    core_info["odf_mimetype"] = mimetype
    core_info["images"] = images
    core_info["image_count"] = len(images)
    return _CoreExtraction(
        text=full_text,
        page_count=page_count,
        low_text_density=not full_text,
        info=core_info,
        markdown="\n".join(rendered).strip() or None,
    )


def _convert_zip_container(content: bytes) -> _CoreExtraction:
    """Route a ZIP by the parts it actually holds.

    This replaced a try-DOCX-then-XLSX exception chain, which could only ever
    reach the two formats named in it: a real .pptx and a real .odt both came
    out of it as ``UnsupportedDocumentType``, and the ladder then escalated to a
    browser that cannot read either. Reading the part names is the mechanism, so
    a container this list has not enumerated still gets one honest attempt
    before the refusal.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = set(archive.namelist())
    except zipfile.BadZipFile as exc:
        raise UnsupportedDocumentType(f"not a readable zip container: {exc}") from exc

    if "mimetype" in names or "META-INF/manifest.xml" in names:
        return _convert_odf_core_local(content)
    if any(_SLIDE_PART_RE.match(name) for name in names) or "ppt/presentation.xml" in names:
        return _convert_pptx_core_local(content)
    if "word/document.xml" in names:
        return _convert_docx_core_local(content)
    if "xl/workbook.xml" in names or any(
        name.startswith("xl/worksheets/") for name in names
    ):
        return _convert_xlsx_core_local(content)
    try:
        return _convert_docx_core_local(content)
    except UnsupportedDocumentType:
        return _convert_xlsx_core_local(content)


#: A body that opens like markup is not delimited data however it is labelled.
#: Object stores serve their 404/403 pages with the ORIGINAL object's
#: content-type, so `text/csv` arriving as an HTML error page is routine.
_MARKUP_PREFIXES = ("<!doctype", "<html", "<?xml", "<rss", "<svg")


def _decode_text(content: bytes) -> str:
    """Decode a text document, preferring the encodings real publishers use.

    ``utf-8-sig`` first because Excel writes a BOM on every CSV it exports and
    a surviving BOM turns the first header into ``\\ufeffMonth``, which then
    matches no column name. ``cp1252`` next (the other thing Excel emits), and
    ``latin-1`` last as the decoding that cannot fail -- any mojibake it
    produces still has to clear the ladder's printable-ratio guard before it is
    ever served, so a bad decode escalates rather than answers.
    """
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("latin-1")


def _convert_csv_core_local(content: bytes, source_name: str) -> _CoreExtraction:
    """DATA-10 / DOC-36: delimited text becomes the same ``Table`` everything
    else emits, via stdlib ``csv`` -- no second parser.

    Raises ``UnsupportedDocumentType`` when the bytes are not actually a grid,
    which is the load-bearing half: the caller then falls through to serving
    the body as ordinary text instead of publishing a row count over prose.
    """
    text = _decode_text(content)
    if text.lstrip()[:16].lower().startswith(_MARKUP_PREFIXES):
        raise UnsupportedDocumentType("markup served with a delimited-text label")
    table = parse_csv_table(text, source=source_name)
    if table is None:
        raise UnsupportedDocumentType(
            "body is not resolvable as delimited data (prose, one column, or "
            "past the row bound)"
        )
    return _CoreExtraction(
        text=text,
        page_count=None,
        low_text_density=False,
        info={
            "table_count": 1,
            "table_shapes": [[table.n_rows, table.n_cols]],
            "columns": list(table.headers),
            "delimited": True,
        },
        # The pipe rendering, not the raw body: it is what every other table
        # producer emits, so a driver reads one shape of table everywhere.
        markdown=table.to_markdown() or None,
        tables=(table,),
    )


#: Content-types that CONTRADICT a ``.csv`` file name rather than merely
#: failing to confirm it. ``text/plain`` and ``application/octet-stream`` are
#: what a server says when it does not know; these are what it says when it
#: does, and a named format beats a file extension every time.
_NOT_DELIMITED_CONTENT_TYPES = ("json", "html", "xml", "javascript", "image/", "pdf")


def _proposes_delimited_data(content_type: str, source_name: str) -> bool:
    """Is there evidence this is delimited data? The content-type is one source
    and the FILE NAME is the other -- measured live, GitHub raw serves every
    ``.csv`` as ``text/plain`` and object stores serve them as
    ``application/octet-stream``, so header-only detection missed both."""
    if content_type in _CSV_CONTENT_TYPES:
        return True
    if any(marker in content_type for marker in _NOT_DELIMITED_CONTENT_TYPES):
        return False
    return names_a_delimited_file(source_name)


def _convert_core_local(
    content: bytes, content_type: str, source_name: str = ""
) -> _CoreExtraction:
    if content_type in _PDF_CONTENT_TYPES or content[:5] == b"%PDF-":
        return _convert_pdf_core_local(content)
    if content_type in _DOCX_CONTENT_TYPES:
        return _convert_docx_core_local(content)
    if content_type in _XLSX_CONTENT_TYPES:
        return _convert_xlsx_core_local(content)
    if content_type in _PPTX_CONTENT_TYPES:
        return _convert_pptx_core_local(content)
    if content_type in _ODF_CONTENT_TYPES:
        return _convert_odf_core_local(content)
    if content[:2] == b"PK":
        # Content-type header absent/lying -- sniff the zip contents.
        return _convert_zip_container(content)
    # LAST, deliberately: every branch above names a binary container, and a
    # zip/PDF whose extension happens to be .csv must still be read as what it
    # is rather than decoded into garbage columns.
    if _proposes_delimited_data(content_type, source_name):
        return _convert_csv_core_local(content, source_name)
    raise UnsupportedDocumentType(f"unsupported document content-type: {content_type!r}")


# ---------------------------------------------------------------------------
# OCR sub-rung: only considered for a low-text-density result.
# ---------------------------------------------------------------------------


def _ocr_subrung(
    core: _CoreExtraction,
    content: bytes,
    content_type: str,
    mode: DependencyMode,
) -> tuple[_CoreExtraction, Dict[str, Any], Optional[str]]:
    if not core.low_text_density:
        return (
            core,
            {
                "ocr_attempted": False,
                "ocr_unavailable": False,
                "ocr_reason": "not_needed",
            },
            None,
        )

    worker = upstreams.worker_for("paddleocr", mode)
    if worker is None:
        return (
            core,
            {
                "ocr_attempted": False,
                "ocr_unavailable": True,
                "ocr_reason": "ocr_unavailable",
            },
            None,
        )
    try:
        if not worker.health_probe():
            return (
                core,
                {
                    "ocr_attempted": False,
                    "ocr_unavailable": True,
                    "ocr_reason": "ocr_unhealthy",
                },
                None,
            )
        raw = upstreams.execute_bounded(
            worker,
            content,
            content_type,
            timeout_seconds=OCR_ADAPTER_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - expose type, never upstream detail
        return (
            core,
            {
                "ocr_attempted": True,
                "ocr_unavailable": True,
                "ocr_reason": f"upstream_failed:{type(exc).__name__}",
            },
            None,
        )

    if not isinstance(raw, dict):
        return (
            core,
            {
                "ocr_attempted": True,
                "ocr_unavailable": True,
                "ocr_reason": "invalid_result",
            },
            None,
        )
    text = str(raw.get("text") or "").strip()
    if not text:
        return (
            core,
            {
                "ocr_attempted": True,
                "ocr_unavailable": True,
                "ocr_reason": "empty_output",
            },
            None,
        )
    recovered = _CoreExtraction(
        text=text,
        page_count=raw.get("page_count") or core.page_count,
        low_text_density=bool(raw.get("low_text_density", False)),
        # OCR recovers the PAGE TEXT. It says nothing about who wrote the
        # document, what it links to, or what was filled into its form -- and
        # dropping `core.info` here discarded every one of those facts, so a
        # scanned form came back with its pages read and its field values gone.
        info=dict(core.info),
        # Same reason, for the same reason: a table already modelled from the
        # bytes is not unmodelled by OCR reading the page text. Nothing reaches
        # here with tables today (the CSV rung sets low_text_density=False), but
        # dropping them silently is how the info bug got in.
        tables=core.tables,
    )
    return (
        recovered,
        {"ocr_attempted": True, "ocr_unavailable": False, "ocr_reason": "used"},
        str(raw.get("markdown") or text),
    )


def convert_document(
    content: bytes,
    content_type: str,
    *,
    mode: DependencyMode = DependencyMode.BUILTIN,
    source_url: str = "",
    filename: str = "",
) -> DocumentResult:
    """Convert a binary document to markdown/text + structure metadata.

    ``BUILTIN`` always uses the zero-dependency parser. ``AUGMENTED`` may
    use locally installed Docling/PaddleOCR workers; unavailable or failed
    workers fall back with typed provenance and never expose exception text.

    *source_url* / *filename* are EVIDENCE, not decoration: a server's
    ``Content-Type`` is frequently wrong about delimited data (measured:
    GitHub raw labels every ``.csv`` ``text/plain``), and the file name is the
    only other thing that knows. They are never used to promote bytes that do
    not parse -- see ``_convert_csv_core_local``.
    """
    normalized_type = _normalize_content_type(content_type)
    source_name = filename or source_url

    backend = "core_local"
    markdown: Optional[str] = None
    docling_state = "disabled_by_mode" if mode is DependencyMode.BUILTIN else "unavailable"
    fallback_reason: Optional[str] = None
    core: Optional[_CoreExtraction] = None

    docling_worker = upstreams.worker_for("docling", mode)
    if docling_worker is not None:
        try:
            if docling_worker.health_probe():
                raw = upstreams.execute_bounded(
                    docling_worker,
                    content,
                    normalized_type,
                    timeout_seconds=DOCUMENT_ADAPTER_TIMEOUT_SECONDS,
                )
                if not isinstance(raw, dict):
                    docling_state = "invalid_result"
                    fallback_reason = "docling_invalid_result"
                else:
                    text = str(raw.get("text") or raw.get("markdown") or "").strip()
                    if text:
                        core = _CoreExtraction(
                            text=text,
                            page_count=raw.get("page_count"),
                            low_text_density=bool(raw.get("low_text_density", False)),
                        )
                        markdown = str(raw.get("markdown") or text)
                        backend = "docling"
                        docling_state = "used"
                    else:
                        docling_state = "empty_output"
                        fallback_reason = "docling_empty_output"
            else:
                docling_state = "unhealthy"
                fallback_reason = "docling_unhealthy"
        except Exception as exc:  # noqa: BLE001 - expose type, never upstream detail
            docling_state = "failed"
            fallback_reason = f"docling_failed:{type(exc).__name__}"
    elif mode is DependencyMode.AUGMENTED:
        fallback_reason = "docling_unavailable"

    if core is None:
        core = _convert_core_local(content, normalized_type, source_name)
        # A format that carries structure (docx heading levels, one xlsx tab
        # per section) renders it; the rest fall back to their plain text.
        markdown = core.markdown or core.text

    core, ocr_info, ocr_markdown = _ocr_subrung(
        core, content, normalized_type, mode
    )
    if ocr_markdown is not None:
        markdown = ocr_markdown
        backend = "paddleocr"
        fallback_reason = None
    structure = {
        "page_count": core.page_count,
        "low_text_density": core.low_text_density,
        **core.info,
        **ocr_info,
    }
    return DocumentResult(
        text=core.text,
        markdown=markdown or core.text,
        page_count=core.page_count,
        structure=structure,
        tables=core.tables,
        provenance={
            "backend": backend,
            "dependency_mode": mode.value,
            "docling_state": docling_state,
            "fallback_reason": fallback_reason,
        },
    )
