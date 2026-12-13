"""Auth-pattern replay orchestration primitives.

This module is deliberately not a Head. It composes an H8 (``KnowledgeArchive``)
stored, redaction-safe login-flow shape with H2's pre-redaction compiled-form
data for the currently mounted session, and replays the flow through the
existing H5 (``BiometricCamouflage``) and H6 (``SecurityVault``) primitives.

It never invents a parallel secret-handling mechanism: password-like field
assignments are always routed through the Task 9 ``SecretHandle`` ->
``InjectionDescriptor`` -> ``BiometricCamouflage.execute_injection`` path --
the same one ``hydra_aci.auth.sessions.LoginOrchestrator`` uses. This module
mints an opaque handle via ``SecurityVault.secret_handle`` and hands Head 5
only the handle id plus a selector hint; the plaintext value is resolved
(via ``SecurityVault.resolve_handle``) and typed
(``camouflage.human_type(element, secret_val, is_secret=True)``) entirely
inside ``execute_injection``, never in this module. This module never reads a
live secret value itself; it only ever forwards a vault key.

Field matching reuses ``AXTreeCompiler._hash_text`` (the same hash function H2
uses to compute the ``name_hash``/``button_name_hash`` values stored by
``KnowledgeArchive.save_auth_pattern``) so a live field name can be matched
against the redaction-safe descriptor without ever storing (or needing) the
raw field name itself.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from .heads.head2_compiler import AXTreeCompiler
from .heads.head6_vault import InjectionDescriptor

HashFn = Callable[[str], str]


def _descriptor_is_secret(descriptor: Dict[str, Any]) -> bool:
    """Return True when a stored field descriptor describes a secret field."""

    field_type = str(descriptor.get("field_type") or "").lower()
    role = str(descriptor.get("role") or "").lower()
    return field_type == "password" or role == "password"


def _match_one_field(
    descriptor: Dict[str, Any],
    live_fields: List[Dict[str, Any]],
    hash_fn: HashFn,
) -> Optional[Dict[str, Any]]:
    """Match a single stored field descriptor to a live compiled-form field."""

    name_hash = descriptor.get("name_hash")
    if name_hash:
        # name_hash is the intended signal for this descriptor — a miss means
        # this exact field is not present on the live form, not "try
        # something looser". Falling through to a field_type match here would
        # let an unrelated stored field (e.g. an OTP box) match the first
        # live field that merely shares a generic field_type.
        for live_field in live_fields:
            if not isinstance(live_field, dict):
                continue
            if hash_fn(str(live_field.get("name") or "")) == name_hash:
                return live_field
        return None
    # Fall back to a field_type match only when the descriptor never had a
    # name_hash to begin with (e.g. a password field whose stored descriptor
    # omits name_hash because the live label is not stable).
    field_type = descriptor.get("field_type")
    if field_type:
        for live_field in live_fields:
            if not isinstance(live_field, dict):
                continue
            if str(live_field.get("field_type") or "").lower() == str(field_type).lower():
                return live_field
    return None


def match_pattern_fields_to_form(
    pattern: Dict[str, Any],
    compiled_form: Dict[str, Any],
    hash_fn: HashFn,
) -> List[Dict[str, Any]]:
    """Pure matcher: map a stored redaction-safe auth pattern onto a live form.

    No I/O — fully unit-testable with plain dicts.

    Args:
        pattern: one record from ``KnowledgeArchive.get_auth_patterns`` —
            ``{"pattern_name": str, "pattern": {"fields": [...],
            "button_name_hash": str}}``. ``pattern["pattern"]["fields"]``
            holds only allow-listed, redaction-safe descriptor keys (role,
            field_type, name_hash — see ``head8_archive.py``'s
            ``_memory_payload_has_secret``); it never contains a live secret.
        compiled_form: H2's pre-redaction internal field list for the
            session's currently compiled form —
            ``{"fields": [{"name": str, "role": str, "field_type": str}, ...],
            "button": {"name": str, "role": str}}``. Real (unhashed) field
            names, not the redacted capability.
        hash_fn: the exact hash function H2 uses to compute ``name_hash``
            (``AXTreeCompiler._hash_text``) — reused here, not reinvented, so
            a live field name hashes to the same value the stored pattern was
            written with.

    Returns:
        A list of assignment dicts: ``{"field": <live field reference from
        compiled_form>, "role": str, "is_secret": bool}``.
    """

    assignments: List[Dict[str, Any]] = []
    stored_fields = ((pattern or {}).get("pattern") or {}).get("fields")
    live_fields = (compiled_form or {}).get("fields")
    if not isinstance(stored_fields, list) or not isinstance(live_fields, list):
        return assignments

    for descriptor in stored_fields:
        if not isinstance(descriptor, dict):
            continue
        matched_field = _match_one_field(descriptor, live_fields, hash_fn)
        if matched_field is None:
            continue
        assignments.append(
            {
                "field": matched_field,
                "role": str(descriptor.get("role") or ""),
                "is_secret": _descriptor_is_secret(descriptor),
            }
        )
    return assignments


def _match_submit_control(
    pattern: Dict[str, Any],
    compiled_form: Dict[str, Any],
    hash_fn: HashFn,
) -> Optional[Dict[str, Any]]:
    """Locate the live submit control the same name_hash-matching way."""

    stored = (pattern or {}).get("pattern") or {}
    button_hash = stored.get("button_name_hash")
    button = (compiled_form or {}).get("button")
    if not button_hash or not isinstance(button, dict) or not button:
        return None
    if hash_fn(str(button.get("name") or "")) == button_hash:
        return button
    return None


def _field_selector(field: Dict[str, Any]) -> str:
    """Build a best-effort CSS selector from a live field's (public) name.

    The field's site-defined label is not user data, so it is safe to embed in
    a selector — only credential *values* must never appear here.
    """

    name = str((field or {}).get("name") or "").strip()
    if not name:
        return "[type='password']"
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return (
        f'input[placeholder*="{escaped}"], input[name*="{escaped}"], '
        f'input[id*="{escaped}"], [type="password"]'
    )


async def replay_auth_pattern(
    session: Dict[str, Any],
    archive: Any,
    domain: str,
    camouflage: Any,
    vault: Any,
    page: Any,
    credentials: Dict[str, str],
    session_id: str,
) -> Dict[str, Any]:
    """Replay a previously stored, redaction-safe login-flow shape.

    Never raises — any failure is reported via the returned dict's
    ``{"attempted": True, "success": False, "reason": ...}`` shape.

    Returns a redaction-safe result dict: pattern name used, success bool, and
    the list of field *roles* filled — never a raw credential value, a live
    element/selector, or anything derived from user-supplied data.
    """

    try:
        patterns = archive.get_auth_patterns(domain) or []
    except Exception as exc:
        return {
            "attempted": True,
            "success": False,
            "reason": f"archive_error:{exc.__class__.__name__}",
        }

    if not patterns:
        return {"attempted": False, "reason": "no_stored_pattern"}

    compiled_form = session.get("compiled_form") if isinstance(session, dict) else None
    if not isinstance(compiled_form, dict) or not compiled_form.get("fields"):
        return {"attempted": True, "success": False, "reason": "no_compiled_form"}

    hash_fn: HashFn = AXTreeCompiler._hash_text
    credentials = credentials or {}

    for pattern in patterns:
        if not isinstance(pattern, dict):
            continue
        try:
            assignments = match_pattern_fields_to_form(pattern, compiled_form, hash_fn)
        except Exception:
            continue
        if not assignments:
            continue

        pattern_name = str(pattern.get("pattern_name") or "")
        try:
            filled_roles = await _fill_assignments(
                assignments, credentials, camouflage, vault, page, session_id, domain
            )
        except Exception as exc:
            return {
                "attempted": True,
                "success": False,
                "pattern_name": pattern_name,
                "reason": exc.__class__.__name__,
            }

        if not filled_roles:
            continue

        try:
            await _click_submit(pattern, compiled_form, hash_fn, camouflage, page)
        except Exception as exc:
            return {
                "attempted": True,
                "success": False,
                "pattern_name": pattern_name,
                "fields_filled": list(filled_roles),
                "reason": f"submit_failed:{exc.__class__.__name__}",
            }

        result = {
            "attempted": True,
            "success": True,
            "pattern_name": pattern_name,
            "fields_filled": list(filled_roles),
        }
        if isinstance(session, dict):
            session.setdefault("events", []).append(
                {
                    "source": "H8",
                    "event": "auth_pattern_replayed",
                    "pattern_name": pattern_name,
                    "fields_filled": list(filled_roles),
                }
            )
        return result

    return {"attempted": True, "success": False, "reason": "no_matching_fields"}


async def _fill_assignments(
    assignments: List[Dict[str, Any]],
    credentials: Dict[str, str],
    camouflage: Any,
    vault: Any,
    page: Any,
    session_id: str,
    domain: Optional[str] = None,
) -> List[str]:
    """Fill each matched field, routing secrets through Head 5's
    ``execute_injection`` seam exclusively -- never a raw DOM write, and
    never a plaintext value held by this module."""

    filled_roles: List[str] = []
    for assignment in assignments:
        role = str(assignment.get("role") or "")
        field = assignment.get("field") or {}
        value = credentials.get(role)
        if value is None:
            continue
        try:
            if assignment.get("is_secret"):
                selector = _field_selector(field)
                vault_key = f"{session_id}_{role}"
                # Mint an opaque handle scoped exactly like the value would
                # be scoped by SecurityVault.get_secret, then hand Head 5
                # only the handle id + selector hint -- never the plaintext.
                handle = vault.secret_handle(
                    vault_key,
                    domain=domain,
                    field_role=role,
                    session=session_id,
                )
                descriptor = InjectionDescriptor(
                    handle_id=handle.handle_id,
                    selector_hint=selector,
                    field_role=role,
                )
                await camouflage.execute_injection(page, descriptor, vault)
            else:
                element = await camouflage.adaptive_locate(
                    page, field.get("name", ""), field.get("role", "")
                )
                if element is None:
                    continue
                await camouflage.human_type(element, value)
        finally:
            del value
        filled_roles.append(role)
    return filled_roles


async def _click_submit(
    pattern: Dict[str, Any],
    compiled_form: Dict[str, Any],
    hash_fn: HashFn,
    camouflage: Any,
    page: Any,
) -> None:
    submit = _match_submit_control(pattern, compiled_form, hash_fn)
    if submit is None:
        return
    submit_name = str(submit.get("name") or "")
    submit_role = str(submit.get("role") or "button")
    submit_element = await camouflage.adaptive_locate(page, submit_name, submit_role)
    await camouflage.human_move_and_click(
        page,
        target_name=submit_name,
        role=submit_role,
        element=submit_element,
    )
