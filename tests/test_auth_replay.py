"""Tests for hydra_aci/auth_replay.py — auth-pattern replay without secret exposure.

Covers:
- match_pattern_fields_to_form(): pure name_hash matching against a compiled
  form, no I/O.
- replay_auth_pattern(): thin orchestrator — routes password-role assignments
  through a SecretHandle -> InjectionDescriptor -> execute_injection seam
  exclusively (Task 9), never returns/leaks a raw secret.
- The mandatory canary-secret redaction test for this new data-touching
  module (project invariant: secrets must never leave H6).
"""
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from hydra_aci.auth_replay import match_pattern_fields_to_form, replay_auth_pattern
from hydra_aci.heads.head2_compiler import AXTreeCompiler
from hydra_aci.heads.head6_vault import InjectionDescriptor, SecretHandle

HASH = AXTreeCompiler._hash_text


def _pattern_record(fields, button_name=None, pattern_name="login"):
    record = {"pattern_name": pattern_name, "pattern": {"fields": fields}}
    if button_name is not None:
        record["pattern"]["button_name_hash"] = HASH(button_name)
    return record


def _compiled_form(field_specs, button=None):
    return {
        "fields": [
            {"name": name, "role": role, "field_type": field_type}
            for name, role, field_type in field_specs
        ],
        "button": button or {},
    }


class TestMatchPatternFieldsToForm:
    """Pure matcher — no fakes needed."""

    def test_match_pattern_fields_to_form_matches_by_name_hash(self):
        pattern = _pattern_record(
            [
                {"role": "username", "field_type": "text", "name_hash": HASH("Username")},
                {"role": "password", "field_type": "password", "name_hash": HASH("Password")},
            ]
        )
        compiled_form = _compiled_form(
            [
                ("Username", "textbox", "text"),
                ("Password", "textbox", "password"),
            ]
        )

        assignments = match_pattern_fields_to_form(pattern, compiled_form, HASH)

        assert len(assignments) == 2
        by_role = {a["role"]: a for a in assignments}
        assert by_role["username"]["field"]["name"] == "Username"
        assert by_role["username"]["is_secret"] is False
        assert by_role["password"]["field"]["name"] == "Password"
        assert by_role["password"]["is_secret"] is True

    def test_match_pattern_fields_to_form_skips_unmatched_descriptors(self):
        pattern = _pattern_record(
            [{"role": "otp", "field_type": "text", "name_hash": HASH("does-not-exist-on-page")}]
        )
        compiled_form = _compiled_form([("Username", "textbox", "text")])

        assert match_pattern_fields_to_form(pattern, compiled_form, HASH) == []

    def test_match_pattern_fields_to_form_handles_missing_shapes(self):
        assert match_pattern_fields_to_form({}, {}, HASH) == []
        assert match_pattern_fields_to_form({"pattern": {}}, {"fields": []}, HASH) == []


class TestReplayAuthPattern:
    def _fakes(self):
        archive = MagicMock()
        vault = MagicMock()
        vault.secret_handle = MagicMock(
            side_effect=lambda key_name, domain=None, field_role=None, session=None, **_: SecretHandle(
                handle_id=f"handle::{key_name}", domain=domain, field_role=field_role
            )
        )
        vault.inject_secret = AsyncMock()
        camouflage = MagicMock()
        camouflage.execute_injection = AsyncMock()
        camouflage.human_type = AsyncMock()
        camouflage.adaptive_locate = AsyncMock(
            side_effect=lambda page, name, role="": {"name": name, "role": role}
        )
        camouflage.human_move_and_click = AsyncMock()
        page = MagicMock()
        return archive, vault, camouflage, page

    @pytest.mark.asyncio
    async def test_replay_auth_pattern_routes_password_role_through_execute_injection(self):
        archive, vault, camouflage, page = self._fakes()
        archive.get_auth_patterns = MagicMock(
            return_value=[
                _pattern_record(
                    [
                        {"role": "username", "field_type": "text", "name_hash": HASH("Username")},
                        {"role": "password", "field_type": "password", "name_hash": HASH("Password")},
                    ],
                    button_name="Log in",
                )
            ]
        )
        session = {
            "compiled_form": _compiled_form(
                [("Username", "textbox", "text"), ("Password", "textbox", "password")],
                button={"name": "Log in", "role": "button"},
            ),
            "events": [],
        }
        secret_value = "hunter2-canary-secret"
        credentials = {"username": "bob", "password": secret_value}

        result = await replay_auth_pattern(
            session, archive, "shop.example", camouflage, vault, page, credentials, "sess-1"
        )

        assert result["attempted"] is True
        assert result["success"] is True
        assert result["pattern_name"] == "login"
        assert sorted(result["fields_filled"]) == ["password", "username"]

        # Never falls back to the raw vault.inject_secret path.
        vault.inject_secret.assert_not_awaited()

        # A handle is minted (scoped to the session), never the plaintext.
        vault.secret_handle.assert_called_once()
        handle_args, handle_kwargs = vault.secret_handle.call_args
        assert handle_args[0] == "sess-1_password"
        assert handle_kwargs["session"] == "sess-1"
        assert handle_kwargs["domain"] == "shop.example"
        assert secret_value not in json.dumps({k: str(v) for k, v in handle_kwargs.items()})

        # Only an opaque InjectionDescriptor crosses into Head 5 -- never a
        # plaintext value.
        camouflage.execute_injection.assert_awaited_once()
        inj_args = camouflage.execute_injection.call_args.args
        descriptor = inj_args[1]
        assert isinstance(descriptor, InjectionDescriptor)
        assert descriptor.field_role == "password"
        assert secret_value not in json.dumps(
            {
                "handle_id": str(descriptor.handle_id),
                "selector_hint": descriptor.selector_hint,
                "field_role": descriptor.field_role,
            }
        )

        camouflage.human_move_and_click.assert_awaited_once()

        # camouflage.human_type is only ever called directly by this module
        # for the non-secret "username" field. The password value is typed
        # exclusively inside BiometricCamouflage.execute_injection (not
        # exercised here as a fake), which never calls back into this
        # module, so the raw secret is never passed to human_type from here.
        camouflage.human_type.assert_awaited_once()
        typed_args = camouflage.human_type.call_args.args
        assert secret_value not in typed_args
        assert typed_args[1] == "bob"

        dumped_result = json.dumps(result)
        assert secret_value not in dumped_result
        assert secret_value not in json.dumps(session["events"])

    @pytest.mark.asyncio
    async def test_replay_auth_pattern_returns_not_attempted_when_no_pattern_stored(self):
        archive, vault, camouflage, page = self._fakes()
        archive.get_auth_patterns = MagicMock(return_value=[])
        session = {"compiled_form": {"fields": []}}

        result = await replay_auth_pattern(
            session, archive, "shop.example", camouflage, vault, page, {"password": "x"}, "sess-1"
        )

        assert result == {"attempted": False, "reason": "no_stored_pattern"}
        vault.secret_handle.assert_not_called()
        camouflage.execute_injection.assert_not_awaited()
        camouflage.human_type.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_replay_auth_pattern_no_compiled_form_is_not_attempted_success(self):
        archive, vault, camouflage, page = self._fakes()
        archive.get_auth_patterns = MagicMock(
            return_value=[_pattern_record([{"role": "password", "field_type": "password"}])]
        )
        session = {}

        result = await replay_auth_pattern(
            session, archive, "shop.example", camouflage, vault, page, {"password": "x"}, "sess-1"
        )

        assert result["attempted"] is True
        assert result["success"] is False
        assert result["reason"] == "no_compiled_form"

    @pytest.mark.asyncio
    async def test_auth_replay_redaction(self):
        """Mandatory canary-secret redaction test for this new module."""
        canary = "HYDRA_CANARY_SECRET_af31c9"
        archive, vault, camouflage, page = self._fakes()
        archive.get_auth_patterns = MagicMock(
            return_value=[
                _pattern_record(
                    [{"role": "password", "field_type": "password", "name_hash": HASH("Password")}],
                    button_name="Log in",
                )
            ]
        )
        session = {
            "compiled_form": _compiled_form(
                [("Password", "textbox", "password")],
                button={"name": "Log in", "role": "button"},
            ),
            "events": [],
        }
        credentials = {"password": canary}

        result = await replay_auth_pattern(
            session, archive, "shop.example", camouflage, vault, page, credentials, "sess-1"
        )

        haystack = json.dumps(result)
        haystack += json.dumps(session.get("events", []))
        haystack += str(vault.inject_secret.call_args)
        haystack += str(vault.secret_handle.call_args)
        haystack += str(camouflage.execute_injection.call_args)
        haystack += str(camouflage.human_type.call_args)
        haystack += str(camouflage.human_move_and_click.call_args)
        haystack += str(camouflage.adaptive_locate.call_args_list)

        assert canary not in haystack
