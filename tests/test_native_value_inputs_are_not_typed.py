"""C-INTERACT 4b/4c: a native value widget is SET, not typed -- and a write that
did not land is reported as a failure.

MEASURED PREMISE (real Chromium, patchright, headless, via Hydra's own
``ActionExecutor._fill_resolved_element``):

    _fill_resolved_element(#d, '2026-09-01') -> returned True; input_value='0001-02-06'
    _fill_resolved_element(#r, '75')         -> returned True; input_value='50'
    _fill_resolved_element(#c, '#ff0000')    -> returned True; input_value='#000000'
    _resolve_form_input('comment') inside iframe -> None

Three of those are the mission's worst outcome in its purest form: a WRONG value
in the field and ``success: True`` reported to the agent loop. ``<input
type=date>`` is a segmented widget -- keystrokes go to whichever segment has
focus, and the '-' separators in an ISO string re-target segments -- so
char-by-char human typing (``human_type``, which types key-by-key for anything
under 40 chars) cannot write one. The same holds for range/color, which have no
text entry at all.

The fix is a value-widget branch: fill the native value, dispatch input/change so
a controlled component sees it, then READ THE WIDGET BACK and only claim success
if the widget agrees.
"""
from __future__ import annotations

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.heads.head5_camouflage import (
    NATIVE_VALUE_INPUT_TYPES,
    BiometricCamouflage,
)


class _NativeInput:
    """A minimal stand-in for a real ``<input type=...>`` element handle.

    ``value`` starts empty; ``fill`` writes it only if ``accepts`` is True, which
    is how a widget that silently rejects a write is modelled.
    """

    def __init__(self, input_type: str, *, accepts: bool = True, coerce=None):
        self.input_type = input_type
        self.value = ""
        self.accepts = accepts
        self._coerce = coerce
        self.typed: list[str] = []
        self.events: list[str] = []

    async def evaluate(self, script, arg=None):
        if "tagName" in script:
            return "INPUT"
        if "el.type" in script:
            return self.input_type
        if "dispatchEvent" in script or "value" in script:
            # the native-setter fallback
            if self.accepts:
                self.value = self._coerce(arg) if self._coerce else str(arg)
            self.events.extend(["input", "change"])
            return True
        return None

    async def focus(self):
        return None

    async def fill(self, value):
        if self.accepts:
            self.value = self._coerce(value) if self._coerce else str(value)

    async def input_value(self):
        return self.value

    async def type(self, ch):
        self.typed.append(ch)


class _TypingCamouflage(BiometricCamouflage):
    """Real H5 policy, but records whether the char-by-char path was taken."""

    def __init__(self):
        super().__init__()
        self.human_type_calls: list = []
        self.typo_rate = 0.0  # deterministic: no Backspace correction path
        self.wpm = 100000  # keep the char-by-char path instant in tests

    async def human_type(self, element, text, is_secret: bool = False):
        self.human_type_calls.append(text)
        await super().human_type(element, text, is_secret=is_secret)


@pytest.mark.parametrize(
    "input_type,value",
    [
        ("date", "2026-09-01"),
        ("time", "14:30"),
        ("month", "2026-09"),
        ("week", "2026-W36"),
        ("datetime-local", "2026-09-01T14:30"),
        ("number", "42"),
        ("range", "75"),
        ("color", "#ff0000"),
    ],
)
@pytest.mark.asyncio
async def test_a_native_value_widget_is_set_not_typed(input_type, value):
    """FORM-42 + APP-14/FORM-26/SHOP-08 (native sliders): the value must land
    EXACTLY, and human_type must never be used to write it."""
    executor = ActionExecutor(sdk=None)
    element = _NativeInput(input_type)
    camouflage = _TypingCamouflage()

    ok = await executor._fill_resolved_element(element, value, camouflage)

    assert ok is True, f"{input_type} write reported as failed"
    assert element.value == value, (
        f"{input_type}: asked for {value!r}, widget holds {element.value!r}"
    )
    assert camouflage.human_type_calls == [], (
        f"{input_type} was typed character-by-character: {camouflage.human_type_calls}"
    )


@pytest.mark.asyncio
async def test_a_native_widget_that_rejects_the_write_is_reported_as_a_failure():
    """SILENT WRONGNESS is the worst outcome available. A widget that ignores the
    write (measured live: range asked 75, held 50) must return False so the agent
    loop has something to react to -- never True over a wrong value."""
    executor = ActionExecutor(sdk=None)
    element = _NativeInput("date", accepts=False)

    ok = await executor._fill_resolved_element(element, "2026-09-01", BiometricCamouflage())

    assert ok is False, "a write that did not land was reported as a success"
    assert element.value == "", "the element should still be empty"


@pytest.mark.asyncio
async def test_a_widget_that_normalises_the_value_still_counts_as_landed():
    """A colour input echoes '#FF0000' as '#ff0000' and a number input may echo
    '42' as '42.0'. Case/numeric normalisation is agreement, not disagreement --
    otherwise the honesty check turns working writes into false failures."""
    executor = ActionExecutor(sdk=None)

    colour = _NativeInput("color", coerce=lambda v: str(v).lower())
    assert await executor._fill_resolved_element(colour, "#FF0000", BiometricCamouflage())

    number = _NativeInput("number", coerce=lambda v: f"{float(v):.1f}")
    assert await executor._fill_resolved_element(number, "42", BiometricCamouflage())


@pytest.mark.asyncio
async def test_a_plain_text_input_still_goes_through_human_typing():
    """Regression guard: the typed branch must be a PURE ADDITION. Every
    currently-passing form class writes text/email/password/search fields."""
    executor = ActionExecutor(sdk=None)
    camouflage = _TypingCamouflage()
    for input_type in ("text", "email", "password", "search", "tel", "url"):
        element = _NativeInput(input_type)
        ok = await executor._fill_resolved_element(element, "hydra", camouflage)
        assert ok is True
        assert camouflage.human_type_calls[-1] == "hydra", (
            f"{input_type} skipped H5 human typing"
        )


def test_the_native_value_type_set_is_exactly_the_non_text_widgets():
    """A text-ish type sliding into this set would route ordinary form fields
    around H5's typing policy -- the one way this change could regress."""
    assert NATIVE_VALUE_INPUT_TYPES == frozenset(
        {"date", "time", "month", "week", "datetime-local", "number", "range", "color"}
    )
    assert not NATIVE_VALUE_INPUT_TYPES & {
        "text", "email", "password", "search", "tel", "url", "textarea"
    }
