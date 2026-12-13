"""A submit_form capability that forgets its fields cannot fill them.

MEASURED LIVE on `https://www.selenium.dev/selenium/web/web-form.html`:

    _registry_seed_tools : 31 tools, submit_form seeds: 0
    registry resolves    : submit_form_submit  (source=CapabilitySource.FORM)
    binding meta keys    : action confidence identity legacy_capability_id
                           postcondition role side_effect source_head source_ref
    form_fields          : 0

`head2_compiler` builds the tool WITH its field map (`"form_fields": form_fields`,
`"submit_button": button_name`), and `bindings.py:514` maps that tool's own
`source_type: "html_form"` to `CapabilitySource.FORM` -- so this IS the compiler's
tool. The map is lost in between, at `_redaction_safe_meta` (`capabilities.py`),
which copies an explicit ALLOWLIST of meta keys. `form_fields` and
`submit_button` are not on it.

Downstream, `_submit_form` builds `by_param` from `form_fields`; with none, every
argument falls back to the raw snake_case parameter name, which no page displays.
That fallback was made survivable separately (`221ff94` de-slugs it), but a
reconstruction should never have been load-bearing: the compiler knew each
field's real label and the executor never received it.

⚠ THIS EXACT DEFECT HAPPENED HERE BEFORE, one key set earlier, and the file says
so above `target_name`:

    "bindings.py's _legacy_binding reads exactly these two keys into
     BrowserBinding.semantic_target, so dropping them here handed the executor a
     browser capability with nothing to resolve -- an H2 download/link capability
     arrived target-less and failed at execution time"

Same shape, same seam, same remedy.

⚠ THE ALLOWLIST IS A REDACTION BOUNDARY AND IT STAYS ONE. The standard for
admitting a key is the one the file already applies to `target_name`: page-visible
text that is "already public in the capability's own tool_name, so nothing new is
exposed". `form_fields` carries `param` / `target` / `placeholder` / `role` -- the
form's own visible labels, never a value the user typed. Tests below pin that an
unknown key is still dropped and that a value-bearing key is not smuggled in.
"""

from __future__ import annotations

from hydra_aci.capabilities import _redaction_safe_meta, _stable_capability_id

#: What `head2_compiler._h2_form_tool` actually attaches.
_FORM_META = {
    "action": "submit_form",
    "role": "form",
    "source_type": "html_form",
    "source_ref": "axtree_form",
    "identity": {"kind": "form", "seed": "web-form"},
    "form_fields": [
        {"param": "text_input", "target": "Text input", "placeholder": "", "role": "textbox"},
        {"param": "password", "target": "Password", "placeholder": "", "role": "textbox"},
    ],
    "submit_button": "Submit",
}


def test_the_field_map_survives_into_the_capability() -> None:
    """THE DEFECT: the executor received a form capability with no fields."""
    safe = _redaction_safe_meta(_FORM_META)

    assert "form_fields" in safe, sorted(safe)
    assert [f["target"] for f in safe["form_fields"]] == ["Text input", "Password"]


def test_the_submit_button_survives_too() -> None:
    """`_submit_form` clicks the button `submit_button` names; without it the
    call has to guess which control submits."""
    assert _redaction_safe_meta(_FORM_META)["submit_button"] == "Submit"


def test_an_unknown_key_is_still_dropped() -> None:
    """THE BOUND. This is an allowlist and it stays one -- widening it by two
    named keys must not turn it into a passthrough."""
    safe = _redaction_safe_meta({**_FORM_META, "some_new_internal_thing": "x", "cookie": "abc"})

    assert "some_new_internal_thing" not in safe
    assert "cookie" not in safe


def test_no_typed_value_rides_along_in_the_field_map() -> None:
    """THE REDACTION BOUND. `form_fields` describes the form's own visible
    labels. If a producer ever put a user-supplied VALUE in one, that would be
    exactly what this boundary exists to stop -- so the shape is pinned."""
    safe = _redaction_safe_meta(_FORM_META)

    for field in safe["form_fields"]:
        assert set(field) <= {"param", "target", "placeholder", "role"}, field


def test_the_capability_id_does_not_shift() -> None:
    """THE OTHER BOUND. `capability_id` keys off `meta["identity"]`, so carrying
    two more keys must not re-identify every form capability -- that would
    invalidate every persisted route plan referencing one."""
    without = dict(_FORM_META)
    without.pop("form_fields")
    without.pop("submit_button")

    assert _stable_capability_id("ns", "submit_form_submit", "html_form", _FORM_META) == \
        _stable_capability_id("ns", "submit_form_submit", "html_form", without)


def test_a_capability_with_no_form_fields_is_unchanged() -> None:
    """The common path: a non-form capability must not gain a key."""
    safe = _redaction_safe_meta({"action": "click", "role": "button", "target_name": "Login"})

    assert "form_fields" not in safe
    assert safe["target_name"] == "Login"
