"""SW-DOC17: the crash became a wrong answer -- a field carrying OTHER fields' values.

dece2b9 removed the round-robin that gave every field the identical 4000-char blob.
What replaced it, ``HydraSDK._fields_from_text``, still assigns THE WHOLE MATCHED CHUNK:
``_search_text_payload`` returns up to three neighbouring lines and all three are joined
into the value. MEASURED at HEAD on a five-field record::

    {"EmployeeName": "EmployeeName: Dana Whitfield\\nEmployeeID: 44821\\n"
                     "Department: Structural Engineering",
     "EmployeeID":   "EmployeeID: 44821\\nDepartment: Structural Engineering\\n"
                     "StartDate: 2019-04-02",
     ...}

``EmployeeName`` is a three-line blob carrying two OTHER fields' values. That is the same
lie as dece2b9, narrower: a caller reading ``EmployeeName`` is handed the employee's ID and
department as though they were the name. Silent wrongness is the worst outcome available.

The invariant this file pins, and which dece2b9's tests did not state:

  * A field's value must be ITS OWN -- it may not carry another REQUESTED field's
    label-and-value. Never a lie by neighbourhood.
  * A field the document does not support stays ``None`` and NAMED in
    ``extraction_incomplete`` (dece2b9's rule, re-asserted on this path).
  * A label with nothing after it is NOT a value: returning the field name back as its
    own value is the same silent wrongness one step smaller.

The existing 'field mentions itself' guard in ``_fields_from_text`` is the owner and is
extended in place -- no second matcher.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

import pytest


# A record whose fields are DISTINGUISHABLE: every value is unique, so a value
# appearing under the wrong field name is unambiguous evidence of contamination.
_RECORD = (
    "ACME CORP EMPLOYEE RECORD\n"
    "EmployeeName: Dana Whitfield\n"
    "EmployeeID: 44821\n"
    "Department: Structural Engineering\n"
    "StartDate: 2019-04-02\n"
    "Salary: 128000\n"
)

_FIELDS = ["EmployeeName", "EmployeeID", "Department", "StartDate", "Salary"]


def test_a_field_does_not_carry_another_fields_value():
    """THE REPRODUCTION. EmployeeName came back as three lines carrying EmployeeID's and
    Department's values."""
    from hydra_aci.sdk import HydraSDK

    out = HydraSDK._fields_from_text(_RECORD, _FIELDS)

    name = out.get("EmployeeName") or ""
    assert "44821" not in name, f"EmployeeName carries EmployeeID's value: {name!r}"
    assert "Structural Engineering" not in name, (
        f"EmployeeName carries Department's value: {name!r}"
    )
    assert "Dana Whitfield" in name, f"EmployeeName lost its own value: {name!r}"


def test_every_field_gets_its_own_value_and_only_its_own():
    """The general rule, not the one axis: NO field may contain ANY other requested
    field's value."""
    from hydra_aci.sdk import HydraSDK

    own = {
        "EmployeeName": "Dana Whitfield",
        "EmployeeID": "44821",
        "Department": "Structural Engineering",
        "StartDate": "2019-04-02",
        "Salary": "128000",
    }

    out = HydraSDK._fields_from_text(_RECORD, _FIELDS)

    for field, expected in own.items():
        value = out.get(field) or ""
        assert expected in value, f"{field} lost its own value: {value!r}"
        for other, other_value in own.items():
            if other == field:
                continue
            assert other_value not in value, (
                f"{field} carries {other}'s value ({other_value!r}): {value!r}"
            )
    assert not out.get("extraction_incomplete"), out.get("extraction_incomplete")


def test_a_label_with_no_value_is_not_a_value():
    """A form field the document leaves blank must be None-and-named, not the label
    echoed back as though it were an answer."""
    from hydra_aci.sdk import HydraSDK

    text = (
        "ACME CORP EMPLOYEE RECORD\n"
        "EmployeeName: Dana Whitfield\n"
        "Department:\n"
        "Salary: 128000\n"
    )

    out = HydraSDK._fields_from_text(text, ["EmployeeName", "Department", "Salary"])

    assert out.get("Department") is None, (
        f"an empty label was served as a value: {out.get('Department')!r}"
    )
    assert "Department" in (out.get("extraction_incomplete") or [])
    assert "Dana Whitfield" in (out.get("EmployeeName") or "")


def test_prose_without_a_label_separator_keeps_its_sentence():
    """The narrowing must not become "labels only": a value stated in prose is still the
    field's own value, and the whole SINGLE line is the honest answer."""
    from hydra_aci.sdk import HydraSDK

    text = (
        "Income in the United States: 2022\n"
        "Current Population Reports\n"
        "Median household income was $74,580 in 2022, a 2.3 percent decline.\n"
        "The official poverty rate in 2022 was 11.5 percent.\n"
    )

    out = HydraSDK._fields_from_text(text, ["median household income", "poverty rate"])

    income = out.get("median household income") or ""
    poverty = out.get("poverty rate") or ""
    assert "74,580" in income, income
    assert "11.5" in poverty, poverty
    assert "11.5" not in income, f"income carries the poverty rate: {income!r}"
    assert "74,580" not in poverty, f"poverty rate carries the income: {poverty!r}"


def test_two_fields_on_one_de_tabulated_row_do_not_leak_into_each_other():
    """A PDF table flattens to one line per ROW, so both fields land on the same
    line -- the contamination window that survives 'one line per field'."""
    from hydra_aci.sdk import HydraSDK

    text = "ACME CORP\nEmployeeID 44821    EmployeeName Dana Whitfield\n"

    out = HydraSDK._fields_from_text(text, ["EmployeeID", "EmployeeName"])

    name = out.get("EmployeeName") or ""
    ident = out.get("EmployeeID") or ""
    assert "Dana Whitfield" in name, name
    assert "44821" not in name, f"EmployeeName carries EmployeeID's value: {name!r}"
    assert "44821" in ident, ident
    assert "Dana Whitfield" not in ident, f"EmployeeID carries the name: {ident!r}"


def test_a_compound_word_is_not_a_label_and_a_value():
    """MEASURED live on arxiv.org/pdf/1706.03762: a bare hyphen read
    "encoder-decoder" as the label `encoder` with the value `decoder`, and the
    empty-value path then imported the unrelated line underneath."""
    from hydra_aci.sdk import HydraSDK

    text = (
        "recurrent language models and encoder-decoder architectures\n"
        "Recurrent models typically factor computation along symbol positions\n"
        "Encoder: The encoder is composed of a stack of 6 identical layers\n"
        "Decoder: The decoder is also composed of a stack of 6 identical layers\n"
    )

    out = HydraSDK._fields_from_text(text, ["Encoder", "Decoder"])

    encoder = out.get("Encoder") or ""
    assert "The encoder is composed" in encoder, encoder
    assert "Recurrent models typically factor" not in encoder, (
        f"a compound word was parsed as a form field: {encoder!r}"
    )
    assert "also composed" in (out.get("Decoder") or "")


class _StubResult:
    """The shape ``FetchLadder.fetch_document`` returns."""

    def __init__(self, markdown: str, metadata: Dict[str, Any]):
        self.content_html = None
        self.markdown = markdown
        self.links: List[str] = []
        self.metadata = metadata
        self.data = None
        self.provenance = None


@pytest.mark.asyncio
async def test_end_to_end_pdf_extract_gives_each_field_its_own_value(monkeypatch):
    """Through ``extract()``'s document route, with the browser wired as a tripwire --
    the surface a caller actually touches."""
    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()

    @asynccontextmanager
    async def _forbidden(*_args, **_kwargs):
        raise AssertionError("reached the browser for a binary document")
        yield  # pragma: no cover

    monkeypatch.setattr(sdk, "_with_page", _forbidden)

    async def _fake_document(target: str, *, authenticated: bool = False) -> Optional[Any]:
        return _StubResult(
            _RECORD, {"content_type": "application/pdf", "document_backend": "builtin"}
        )

    monkeypatch.setattr(sdk, "_fetch_document_via_ladder", _fake_document)

    out = await sdk.extract(
        "https://example.com/record.pdf",
        {
            "type": "object",
            "properties": {
                "EmployeeName": {"type": "string"},
                "Department": {"type": "string"},
                "FavouriteColour": {"type": "string"},
            },
        },
    )

    assert out.get("browser_launched") is False
    assert "Dana Whitfield" in (out.get("EmployeeName") or "")
    assert "44821" not in (out.get("EmployeeName") or "")
    assert "Structural Engineering" in (out.get("Department") or "")
    assert out.get("FavouriteColour") is None
    assert "FavouriteColour" in (out.get("extraction_incomplete") or [])
