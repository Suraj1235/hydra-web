"""Descriptor matching: §11.5 weights and thresholds with BUILD decision 3's gates."""

from __future__ import annotations

from hydra_aci.core.page import matching
from hydra_aci.core.schema import ElementDescriptor


def button(name: str, row: str | None = None, **kwargs: object) -> ElementDescriptor:
    return ElementDescriptor(role="button", name=name, row_key=row, **kwargs)  # type: ignore[arg-type]


def test_removed_row_never_binds_the_remaining_neighbour() -> None:
    """SCH-20/EXE-14: after a removal the only sibling left is not the one meant (report 10 §2.6)."""

    old = ElementDescriptor(role="spinbutton", name="Quantity", row_key="Stoneware mug",
                            attrs={"name": "qty", "type": "number"}, region="main:Cart")
    remaining = old.evolve(row_key="Linen apron")
    for write in (False, True):
        assert matching.bind(old, [remaining], write=write).index is None


def test_same_record_is_bound_after_a_reorder() -> None:
    """EXE-5: a descriptor names an element, not a position."""

    old = button("Add to cart", "Stoneware mug")
    others = [button("Add to cart", "Linen apron"), button("Add to cart", "Oak board"), button("Add to cart", "Stoneware mug")]
    found = matching.bind(old, others, write=True)
    assert found.index == 2 and found.margin >= 0.12


def test_opposite_labels_never_bind_even_with_the_same_form_target() -> None:
    """EXE-24: "Accept all"/"Reject all" and "Pay now"/"Pay later" are never swapped."""

    for wanted_name, live_name in (("Accept all", "Reject all"), ("Pay now", "Pay later"), ("Enable", "Disable")):
        old = button(wanted_name, target="/consent")
        for write in (False, True):
            assert matching.bind(old, [button(live_name, target="/consent")], write=write).index is None


def test_different_numbers_are_different_things() -> None:
    """A 09:00 booking never binds to the 10:00 one after the 09:00 one is gone."""

    old = button("Book yoga 09:00", "Monday 09:00")
    assert matching.bind(old, [button("Book yoga 10:00", "Monday 10:00")], write=False).index is None
    assert matching.lexical("Cart (2)", "Cart (3)") > 0.7  # a counter badge is not identity


def test_write_needs_same_name_or_an_unshared_identical_target() -> None:
    """EXE-24: a side-effect step needs more than a similar name."""

    old = button("Place order", target="/order")
    renamed = button("Place your order", target="/order")
    assert matching.bind(old, [renamed], write=True).index == 0  # identical and only target
    shared = [renamed, button("Save for later", target="/order")]
    assert matching.bind(old, shared, write=True).index is None
    assert matching.bind(old, [button("Place order now", target="/other")], write=True).index is None


def test_two_identical_elements_are_ambiguous() -> None:
    """EXE-14: a duplicated element fails rather than picking the first."""

    found = matching.bind(button("Delete"), [button("Delete"), button("Delete")], write=False)
    assert found.index is None and found.margin == 0.0 and "close" in found.reason


def test_a_role_alone_never_binds_and_context_alone_cannot_name() -> None:
    """Old behaviour kept (report 08 §2.3): a role match or an empty target matches nothing."""

    assert matching.bind(ElementDescriptor(role="button"), [button("Buy")], write=False).index is None
    old = ElementDescriptor(role="button", region="main", row_key="Mug")
    assert matching.bind(old, [ElementDescriptor(role="button", region="main", row_key="Mug")], write=False).index is None


def test_presence_is_looser_than_binding_and_role_only_presence_works() -> None:
    """§14.5: "element present" can be a role (an alert appears); absence needs no near match."""

    alert = ElementDescriptor(role="alert")
    assert matching.presence(alert, [ElementDescriptor(role="status")]) == 1.0
    assert matching.presence(button("Checkout"), [button("Delete account")]) < matching.PRESENT_FLOOR


def test_incompatible_roles_do_not_match() -> None:
    assert matching.bind(button("Search"), [ElementDescriptor(role="textbox", name="Search")], write=False).index is None
    link = ElementDescriptor(role="link", name="Search")
    assert matching.bind(button("Search"), [link], write=False).index == 0  # a button restyled as a link


def test_a_nameless_container_binds_only_when_it_is_the_only_one_and_never_for_a_write() -> None:
    """§12.3: "the table" is addressable; two tables are ambiguous; a write never binds by kind alone."""

    table = ElementDescriptor(role="table")
    one = [ElementDescriptor(role="table", name="Prices"), button("Buy")]
    assert matching.bind(table, one, write=False).index == 0
    assert matching.bind(table, one, write=True).index is None
    assert matching.bind(table, [*one, ElementDescriptor(role="table")], write=False).index is None
