"""ITEM 97 -- a head's contract must live in the head, not only in MASTERGUIDE.md.

Six of the eight head modules carried NO module docstring at all, so the only
written statement of what they own, what they refuse to do, and which invariant
a maintainer must not break was ``MASTERGUIDE.md`` -- a separate file with no
mechanism keeping it true. That is doc-drift by construction, and this repo has
already measured MASTERGUIDE claims that the code contradicts (see the
``MASTERGUIDE`` notes stamped into the new docstrings).

The premise as handed to the unit said SEVEN of eight were missing. Measured:
``head6_vault.py`` already carries a substantive module docstring (key
durability, key identity, rotation, keychain, legacy load) -- that half of the
premise is ALREADY CLOSED and head6 is deliberately left byte-identical. The
seventh missing one is ``head1_scout.py``, which this unit does not own.

The three required elements are asserted by their headings so the check is
mechanical rather than a matter of taste.
"""

import importlib

import pytest

# The six modules this unit adds a contract docstring to.
_HEAD_MODULES = [
    "hydra_aci.heads.head2_compiler",
    "hydra_aci.heads.head3_sniffer",
    "hydra_aci.heads.head4_schema",
    "hydra_aci.heads.head5_camouflage",
    "hydra_aci.heads.head7_router",
    "hydra_aci.heads.head8_archive",
]

# Headings that make the three required elements mechanically checkable.
_REQUIRED_SECTIONS = (
    "Responsible for",
    "Deliberately NOT",
    "The invariant a maintainer would otherwise break",
)


@pytest.mark.parametrize("module_name", _HEAD_MODULES)
def test_head_module_states_its_own_contract(module_name: str) -> None:
    module = importlib.import_module(module_name)
    doc = module.__doc__

    assert doc, (
        f"{module_name} has NO module docstring, so its responsibilities exist "
        "only in MASTERGUIDE.md -- doc-drift by construction."
    )
    for heading in _REQUIRED_SECTIONS:
        assert heading in doc, (
            f"{module_name}'s module docstring is missing the {heading!r} "
            "section; a contract that omits what the head refuses to do, or the "
            "invariant that breaks silently, is the part a maintainer needs."
        )


def test_head6_vault_docstring_was_already_present() -> None:
    """head6 is the ALREADY-CLOSED half of the item-97 premise.

    Recorded as a test rather than a note so a later unit does not "add" a
    docstring that has been there all along.
    """
    module = importlib.import_module("hydra_aci.heads.head6_vault")
    doc = module.__doc__ or ""
    assert "AES-256-GCM" in doc and "Key durability" in doc, (
        "head6_vault.py was measured as ALREADY carrying a substantive module "
        "docstring; if this fails, the premise moved and item 97 must be re-measured."
    )
