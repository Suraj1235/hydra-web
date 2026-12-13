"""FORM-MIXED: a form's radios and checkboxes are SELECTED, never typed into.

MEASURED LIVE, four times, on https://httpbin.org/forms/post (fill customer
name / telephone / e-mail, then submit)::

    submit_form_submit_order -> status='failed'  success=False
       "Unresolved field(s): customer_name, e_mail_address, small, medium,
        large, bacon, extra_cheese, onion, mushroom"

Six of those nine are the pizza form's size RADIOS and topping CHECKBOXES, and
they were unresolved because a value was TYPED at them: the read-back saw the
control still holding exactly what it held before (value lengths 5, 6, 5, 5, 5,
8 -- ``small``/``medium``/``large``/``bacon``/``onion``/``mushroom``), so the
honest write-verification correctly refused the write. The write was refused;
the ACTION was wrong. Two independent defects put it there:

1. ``head2_compiler._h2_form_tool`` marked EVERY discovered field required when
   the AXTree said nothing about it (``input_node.get("required") is not False``
   -- an absent property is ``None``, and ``None is not False``). So the driver
   was *obliged* to supply a value for controls that hold a STATE, not text.

2. ``action_executor._fill_resolved_element`` dispatches by element kind
   (``<select>`` -> selectOption, native value widget -> set-and-read-back,
   everything else -> human typing) and had NO branch for
   ``input[type=checkbox|radio]``, so they fell through to typing. One
   unresolved field then fails the whole compound call.

The aggravating third: ``submit_form``'s own description says "Prefer this over
typing the fields individually" and the tool sits at menu position 0 -- Hydra
recommends first the one path that cannot do mixed forms. Mixed forms (text +
radio + checkbox) are most real forms: checkout, signup, preferences, filters.

THE FIX IS AT THE ONE SEAM THAT ALREADY DISPATCHES BY ELEMENT KIND. A checkable
input is set through Head 5's ``human_move_and_click`` -- the SAME owner
``ActionExecutor._click`` uses for a compiled ``click_*`` radio tool, which also
buys the ``display:none``-input fallback chain that label-operated controls
need -- and then the ``checked`` state is READ BACK, because a click that
changed nothing reported as success is the worst outcome available.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.heads.head2_compiler import AXTreeCompiler


# --------------------------------------------------------------------------
# The compiler half: an option the tree is silent about is not a required value
# --------------------------------------------------------------------------


def _httpbin_pizza_form() -> dict:
    """The AXTree shape of https://httpbin.org/forms/post.

    Three text fields, three size radios, four topping checkboxes, one submit.
    Nothing carries an explicit ``required`` property -- exactly what a real
    AXTree read of that page produces.
    """
    return {
        "simplified": {
            "role": "RootWebArea",
            "name": "httpbin forms",
            "children": [
                {
                    "role": "form",
                    "name": "order",
                    "children": [
                        {"role": "textbox", "name": "Customer name"},
                        {"role": "textbox", "name": "Telephone"},
                        {"role": "textbox", "name": "E-mail address"},
                        {"role": "radio", "name": "Small"},
                        {"role": "radio", "name": "Medium"},
                        {"role": "radio", "name": "Large"},
                        {"role": "checkbox", "name": "Bacon"},
                        {"role": "checkbox", "name": "Extra Cheese"},
                        {"role": "checkbox", "name": "Onion"},
                        {"role": "checkbox", "name": "Mushroom"},
                        {"role": "button", "name": "Submit order"},
                    ],
                }
            ],
        }
    }


def _form_tool(dom: dict) -> dict:
    capabilities = AXTreeCompiler().compile_capabilities(dom, namespace="httpbin.org")
    return next(cap for cap in capabilities if cap["source_type"] == "html_form")


def _param_for(form: dict, fragment: str) -> str:
    return next(
        name
        for name in form["input_schema"]["properties"]
        if fragment in name.lower()
    )


class TestAnOptionIsNotARequiredValue:
    def test_a_radio_the_tree_is_silent_about_is_not_required(self) -> None:
        """The live failure's first cause. A radio holds a state whose default
        ("leave it as the page left it") is a legitimate answer, so demanding a
        value for it forces the driver to invent one."""
        form = _form_tool(_httpbin_pizza_form())
        required = form["input_schema"]["required"]

        for fragment in ("small", "medium", "large"):
            assert _param_for(form, fragment) not in required, (
                f"the {fragment!r} radio is demanded as a required value"
            )

    def test_a_checkbox_the_tree_is_silent_about_is_not_required(self) -> None:
        form = _form_tool(_httpbin_pizza_form())
        required = form["input_schema"]["required"]

        for fragment in ("bacon", "cheese", "onion", "mushroom"):
            assert _param_for(form, fragment) not in required, (
                f"the {fragment!r} checkbox is demanded as a required value"
            )

    def test_the_text_fields_are_still_required(self) -> None:
        """The narrow fix: 'required when the tree is silent' stays correct for
        a control that genuinely needs a value. Dropping it would make the
        one-call fill optional everywhere and re-open the empty-submit class."""
        form = _form_tool(_httpbin_pizza_form())
        required = form["input_schema"]["required"]

        for fragment in ("customer", "telephone", "mail"):
            assert _param_for(form, fragment) in required, (
                f"the {fragment!r} text field stopped being required"
            )

    def test_a_checkbox_the_tree_explicitly_requires_stays_required(self) -> None:
        """"I accept the terms" is a real required checkbox. An EXPLICIT
        ``required`` is provenance and must still be honoured."""
        dom = {
            "simplified": {
                "role": "RootWebArea",
                "name": "signup",
                "children": [
                    {
                        "role": "form",
                        "name": "signup",
                        "children": [
                            {"role": "textbox", "name": "Email"},
                            {
                                "role": "checkbox",
                                "name": "I accept the terms",
                                "required": True,
                            },
                            {"role": "button", "name": "Sign up"},
                        ],
                    }
                ],
            }
        }
        form = _form_tool(dom)

        accept = _param_for(form, "accept")
        assert accept in form["input_schema"]["required"]
        assert form["input_schema"]["properties"][accept]["x-provenance"]["required"] is True

    def test_the_description_tells_the_driver_an_option_is_not_text(self) -> None:
        """The description is a real lever: it sits at menu position 0 and says
        "prefer this". If it recommends the path, it must also say what the
        option fields take, or the driver types 'small' at a radio again."""
        form = _form_tool(_httpbin_pizza_form())
        description = form["description"].lower()
        small = _param_for(form, "small")
        field_description = form["input_schema"]["properties"][small]["description"].lower()

        assert "true" in description, description
        assert "option" in description, description
        assert "true" in field_description, field_description


# --------------------------------------------------------------------------
# The executor half: the checkable branch of the one dispatch-by-kind seam
# --------------------------------------------------------------------------


class _Element:
    """A stand-in for a resolved element handle, mirroring the JS the executor
    actually evaluates (tagName / el.type / checked-state / read-back)."""

    def __init__(
        self,
        tag: str = "input",
        input_type: str = "text",
        *,
        checked: bool = False,
        value: str = "",
        takes_click: bool = True,
    ) -> None:
        self.tag = tag
        self.input_type = input_type
        self.checked = checked
        self.value = value
        self.takes_click = takes_click
        self.typed: List[str] = []

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        # Dispatch on markers unique to each script the executor really runs,
        # in a fixed order, so the stand-in cannot answer the wrong probe.
        if "actual_length" in script:  # JS_HANDLE_TEXT_CONTAINS read-back
            want = str(arg or "")
            return {
                "found": True,
                "matched": bool(want) and want in self.value,
                "actual_length": len(self.value),
            }
        if "tagName" in script:
            return self.tag.upper()
        if "el.type" in script:
            return self.input_type
        if "checked" in script:
            return self.checked
        return None

    async def focus(self) -> None:
        return None

    async def type(self, ch: str) -> None:
        self.typed.append(ch)
        # A checkable input IGNORES keystrokes -- this is the measured live
        # behaviour (the six controls still held small/medium/large/bacon/
        # onion/mushroom after the write).
        if self.input_type not in {"checkbox", "radio"}:
            self.value += ch

    async def input_value(self) -> str:
        return self.value

    def click(self) -> None:
        if self.takes_click:
            self.checked = not self.checked


class _Camouflage:
    """Records which Head 5 primitive each field went through."""

    def __init__(self) -> None:
        self.typed: List[str] = []
        self.clicked: List[Any] = []
        self.pressed: List[Any] = []

    async def human_type(self, element: Any, text: str, is_secret: bool = False) -> None:
        self.typed.append(text)
        for ch in text:
            await element.type(ch)

    async def human_move_and_click(
        self,
        page: Any,
        target_name: str = "",
        role: str = "",
        element: Any = None,
        fallback_selector: str = "",
    ) -> None:
        self.clicked.append(element)
        element.click()

    async def human_click_locator(self, page: Any, scope: Any, target_name: str = "") -> None:
        self.clicked.append(scope)

    async def human_press_locator(self, scope: Any, key: str) -> None:
        self.pressed.append((scope, key))

    async def adaptive_locate(self, page: Any, target_name: str, target_role: str = "") -> Any:
        return None


class _Page:
    """Serves resolved elements by the human target the compiler recorded."""

    def __init__(self, fields: Dict[str, _Element], submit: Optional[Any] = None) -> None:
        self.fields = fields
        self.submit = submit
        self.url = "https://httpbin.org/forms/post"

    async def wait_for_selector(self, selector: str, timeout: int = 0) -> Any:
        for target, element in self.fields.items():
            if f'"{target}"' in selector:
                return element
        raise RuntimeError("no match")

    async def query_selector(self, selector: str) -> Any:
        return self.submit

    async def evaluate(self, script: str, arg: Any = None) -> Any:
        return 1

    async def wait_for_timeout(self, ms: int) -> None:
        return None


@pytest.mark.asyncio
async def test_a_checkbox_is_selected_not_typed_into() -> None:
    """The measured failure, at the seam: a checkbox that a value was typed at
    kept its own value ('bacon', 5 chars) and the write was refused."""
    executor = ActionExecutor(sdk=None)
    box = _Element(input_type="checkbox", value="bacon", checked=False)
    camouflage = _Camouflage()

    ok = await executor._fill_resolved_element(box, "true", camouflage, page=_Page({}))

    assert ok is True, "selecting a checkbox was reported as a failed fill"
    assert box.checked is True
    assert camouflage.typed == [], f"the checkbox was typed into: {camouflage.typed}"
    assert box.typed == []


@pytest.mark.asyncio
async def test_a_checkbox_already_in_the_asked_for_state_is_left_alone() -> None:
    """A click TOGGLES. Clicking a box that is already checked would UNCHECK
    it -- reporting success while doing the opposite of what was asked."""
    executor = ActionExecutor(sdk=None)
    box = _Element(input_type="checkbox", checked=True)
    camouflage = _Camouflage()

    ok = await executor._fill_resolved_element(box, "yes", camouflage, page=_Page({}))

    assert ok is True
    assert box.checked is True
    assert camouflage.clicked == [], "an already-selected option was toggled off"


@pytest.mark.asyncio
async def test_false_deselects_a_selected_checkbox() -> None:
    executor = ActionExecutor(sdk=None)
    box = _Element(input_type="checkbox", checked=True)
    camouflage = _Camouflage()

    ok = await executor._fill_resolved_element(box, "false", camouflage, page=_Page({}))

    assert ok is True
    assert box.checked is False


@pytest.mark.asyncio
async def test_an_option_that_refused_the_click_is_reported_as_failed() -> None:
    """SILENT WRONGNESS IS THE WORST OUTCOME AVAILABLE: the state is read back
    and a control that did not move is a False the agent loop can react to."""
    executor = ActionExecutor(sdk=None)
    box = _Element(input_type="checkbox", checked=False, takes_click=False)

    ok = await executor._fill_resolved_element(box, "true", _Camouflage(), page=_Page({}))

    assert ok is False, "a click that changed nothing was reported as a success"


@pytest.mark.asyncio
async def test_a_radio_cannot_be_deselected_by_clicking_it() -> None:
    """Clicking a selected radio does NOT clear it -- the browser ignores it.
    Claiming otherwise would be a confident wrong answer; the honest answer is
    'I could not do that', which names the remedy (select another option)."""
    executor = ActionExecutor(sdk=None)
    radio = _Element(input_type="radio", checked=True)
    camouflage = _Camouflage()

    ok = await executor._fill_resolved_element(radio, "false", camouflage, page=_Page({}))

    assert ok is False
    assert radio.checked is True
    assert camouflage.clicked == []


@pytest.mark.asyncio
async def test_a_text_input_still_goes_through_head_5_typing() -> None:
    """Regression guard for the seam: the checkable branch must be a PURE
    ADDITION. Every passing form class writes text fields through here."""
    executor = ActionExecutor(sdk=None)
    camouflage = _Camouflage()

    for input_type in ("text", "email", "password", "search", "tel", "url"):
        field = _Element(input_type=input_type)
        ok = await executor._fill_resolved_element(field, "hydra", camouflage, page=_Page({}))
        assert ok is True, f"{input_type} write reported as failed"
        assert camouflage.typed[-1] == "hydra", f"{input_type} skipped H5 typing"


@pytest.mark.asyncio
async def test_a_mixed_form_fills_and_submits_in_one_call() -> None:
    """The whole point: text + radio + checkbox in ONE ``submit_form`` call, the
    call the tool description tells the driver to prefer."""
    executor = ActionExecutor(sdk=None)
    name = _Element(input_type="text")
    medium = _Element(input_type="radio")
    bacon = _Element(input_type="checkbox")
    submit = object()
    page = _Page(
        {"Customer name": name, "Medium": medium, "Bacon": bacon},
        submit=submit,
    )
    camouflage = _Camouflage()
    meta = {
        "_camouflage": camouflage,
        "submit_button": "Submit order",
        "form_fields": [
            {"param": "customer_name", "target": "Customer name", "role": "textbox"},
            {"param": "medium", "target": "Medium", "role": "radio"},
            {"param": "bacon", "target": "Bacon", "role": "checkbox"},
        ],
    }

    result = await executor._submit_form(
        page,
        meta,
        {"customer_name": "Hydra", "medium": "true", "bacon": "true"},
        "session",
    )

    assert result["success"] is True, result.get("error")
    assert result.get("submitted") is True
    assert name.value == "Hydra"
    assert medium.checked is True
    assert bacon.checked is True


@pytest.mark.asyncio
async def test_two_options_from_one_group_are_not_both_claimed() -> None:
    """A radio group is MUTUALLY EXCLUSIVE: selecting 'large' clears 'small'.
    Each selection verified fine at the moment it was made, which is not the
    same as it still holding at submit time -- so they are re-read once at the
    end, and the contradiction is refused instead of reported as three
    selections the page never held together."""
    executor = ActionExecutor(sdk=None)
    group: List[_Element] = []

    def _radio() -> _Element:
        element = _Element(input_type="radio")
        group.append(element)
        return element

    small, large = _radio(), _radio()

    def _select_only(chosen: _Element) -> None:
        for member in group:
            member.checked = member is chosen

    small.click = lambda: _select_only(small)  # type: ignore[method-assign]
    large.click = lambda: _select_only(large)  # type: ignore[method-assign]

    page = _Page({"Small": small, "Large": large}, submit=object())
    meta = {
        "_camouflage": _Camouflage(),
        "form_fields": [
            {"param": "small", "target": "Small", "role": "radio"},
            {"param": "large", "target": "Large", "role": "radio"},
        ],
    }

    result = await executor._submit_form(
        page, meta, {"small": "true", "large": "true"}, "session"
    )

    assert result["success"] is False, "two options from one group were both claimed"
    assert result["failed_fields"] == ["small"]
    assert result["filled_fields"] == ["large"]
    assert "mutually exclusive" in result["error"].lower(), result["error"]
    assert small.checked is False and large.checked is True


@pytest.mark.asyncio
async def test_a_partial_fill_says_what_it_already_entered() -> None:
    """A form it could not fully fill is NOT submitted -- a half-filled order is
    a wrong mutation. But the fields that DID land must be named as already
    entered, or the driver re-types them and burns its budget re-doing work
    (the measured ``corrective_turn_budget_exhausted`` thrash)."""
    executor = ActionExecutor(sdk=None)
    name = _Element(input_type="text")
    stuck = _Element(input_type="checkbox", takes_click=False)
    page = _Page({"Customer name": name, "Bacon": stuck})
    meta = {
        "_camouflage": _Camouflage(),
        "form_fields": [
            {"param": "customer_name", "target": "Customer name", "role": "textbox"},
            {"param": "bacon", "target": "Bacon", "role": "checkbox"},
        ],
    }

    result = await executor._submit_form(
        page, meta, {"customer_name": "Hydra", "bacon": "true"}, "session"
    )

    assert result["success"] is False
    assert result["filled_fields"] == ["customer_name"]
    assert result["failed_fields"] == ["bacon"]
    error = result["error"].lower()
    assert "customer_name" in error, error
    assert "already" in error, error
