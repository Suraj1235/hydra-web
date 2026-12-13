"""`hydra identity` prints the public material an operator must host and register.

Only public material: the keyid, the JWKS, the signed directory response and
the registration steps. The seed stays in the vault. Off until
HYDRA_SIGNATURE_AGENT is set, and it says so instead of inventing an identity
nobody can look up.
"""
from __future__ import annotations

import json

import pytest

from hydra_aci import web_bot_auth as wba
from hydra_aci.cli import commands
from hydra_aci.cli.parser import build_parser


class _FakeVault:
    store: dict = {}

    def __init__(self, key=None):
        pass

    def get_secret(self, key_name, **_):
        if key_name not in self.store:
            raise KeyError(key_name)
        return self.store[key_name]

    def set_secret(self, key_name, secret_value, **_):
        self.store[key_name] = secret_value


@pytest.fixture
def fake_vault(monkeypatch):
    _FakeVault.store = {}
    import hydra_aci.heads.head6_vault as vault_mod
    monkeypatch.setattr(vault_mod, "SecurityVault", _FakeVault)
    return _FakeVault


def test_the_subcommand_parses():
    ns = build_parser().parse_args(["identity", "--json", "--ttl", "3600"])
    assert ns.command == "identity" and ns.json is True and ns.ttl == 3600
    assert build_parser().parse_args(["identity"]).ttl == 86400


def test_off_until_an_agent_is_configured(monkeypatch, capsys):
    monkeypatch.delenv("HYDRA_SIGNATURE_AGENT", raising=False)
    rc = commands._run_identity_command(build_parser().parse_args(["identity", "--json"]))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["configured"] is False and "HYDRA_SIGNATURE_AGENT" in out["hint"]


def test_prints_public_material_only_and_a_verifiable_directory(monkeypatch, capsys, fake_vault):
    monkeypatch.setenv("HYDRA_SIGNATURE_AGENT", "https://agent.example")
    monkeypatch.delenv("HYDRA_SIGNATURE_AGENT_FORMAT", raising=False)
    rc = commands._run_identity_command(build_parser().parse_args(["identity", "--json", "--ttl", "7200"]))
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["configured"] is True and out["agent"] == "https://agent.example"
    assert out["directory_url"] == "https://agent.example/.well-known/http-message-signatures-directory"
    assert out["jwks"]["keys"][0]["kty"] == "OKP" and "d" not in out["jwks"]["keys"][0]
    assert wba.jwk_thumbprint(out["jwks"]["keys"][0]) == out["keyid"]
    # the seed itself is nowhere in the output
    seed_b64 = fake_vault.store[wba.VAULT_SECRET_NAME]
    assert seed_b64 not in json.dumps(out)
    # the printed directory response verifies against the printed key
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    x = out["jwks"]["keys"][0]["x"]
    public = Ed25519PublicKey.from_public_bytes(wba._b64url_decode(x))
    assert wba.verify_directory(public, "https://agent.example", out["directory_headers"]) is True
    assert ";expires=" in out["directory_headers"]["Signature-Input"]
    assert any("Bot Submission Form" in step for step in out["register"])


def test_the_same_identity_comes_back_on_a_second_run(monkeypatch, capsys, fake_vault):
    monkeypatch.setenv("HYDRA_SIGNATURE_AGENT", "https://agent.example")
    commands._run_identity_command(build_parser().parse_args(["identity", "--json"]))
    first = json.loads(capsys.readouterr().out)["keyid"]
    commands._run_identity_command(build_parser().parse_args(["identity", "--json"]))
    second = json.loads(capsys.readouterr().out)["keyid"]
    assert first == second


def test_plain_output_names_the_host_url_and_the_registration_step(monkeypatch, capsys, fake_vault):
    monkeypatch.setenv("HYDRA_SIGNATURE_AGENT", "https://agent.example")
    commands._run_identity_command(build_parser().parse_args(["identity"]))
    out = capsys.readouterr().out
    assert "https://agent.example/.well-known/http-message-signatures-directory" in out
    assert "keyid" in out and "Bot Submission Form" in out
