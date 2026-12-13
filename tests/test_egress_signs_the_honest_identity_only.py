"""Egress signs the honest identity on every hop -- and never the disguise.

Web Bot Auth headers are signed over ONE hop's `@authority`, so each redirect
hop must carry its own signature and a previous hop's must not leak forward.
The browser-mimicking escalation retry must carry NO signature at all: putting
Hydra's name under a disguise would be worse than either alone. And identity
must never be the reason a page is not fetched: a signer that raises leaves the
request unsigned, as it was before signing existed.

The identity is configured from `HydraConfig.signature_agent`
(HYDRA_SIGNATURE_AGENT), its seed lives in the vault, and the SDK installs one
process-wide signer because `EgressPolicy()` is built in four places with no
arguments. Off by default.
"""
from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from hydra_aci import egress as eg
from hydra_aci import web_bot_auth as wba
from hydra_aci.config import HydraConfig

AGENT = "https://agent.example"


@pytest.fixture
def no_default_signer():
    eg.set_default_request_signer(None)
    yield
    eg.set_default_request_signer(None)


def _identity_and_policy():
    ident = wba.Identity.generate()
    policy = eg.EgressPolicy(request_signer=lambda url: ident.sign_request(url, agent=AGENT))
    return ident, policy


def test_config_reads_the_agent_from_the_environment(monkeypatch):
    monkeypatch.delenv("HYDRA_SIGNATURE_AGENT", raising=False)
    monkeypatch.delenv("HYDRA_SIGNATURE_AGENT_FORMAT", raising=False)
    assert HydraConfig().signature_agent is None
    assert HydraConfig().signature_agent_format == "string"
    monkeypatch.setenv("HYDRA_SIGNATURE_AGENT", "https://agent.example/")
    monkeypatch.setenv("HYDRA_SIGNATURE_AGENT_FORMAT", "DICT")
    cfg = HydraConfig()
    assert cfg.signature_agent == "https://agent.example"
    assert cfg.signature_agent_format == "dict"


def test_a_hop_is_signed_for_its_own_authority_and_verifies(no_default_signer):
    ident, policy = _identity_and_policy()
    headers = policy._signed_for_hop({"User-Agent": eg.DEFAULT_USER_AGENT, "Host": "www.example.com"}, "https://www.example.com/x")
    assert {k.lower() for k in headers} >= {"signature-agent", "signature-input", "signature", "user-agent", "host"}
    assert wba.verify(ident.public_key, "https://www.example.com/x", headers) is True
    assert wba.verify(ident.public_key, "https://other.example/x", headers) is False


def test_a_previous_hops_signature_never_leaks_into_the_next(no_default_signer):
    ident, policy = _identity_and_policy()
    first = policy._signed_for_hop({"User-Agent": eg.DEFAULT_USER_AGENT}, "https://a.example/")
    second = policy._signed_for_hop(first, "https://b.example/")
    assert second["Signature-Input"] != first["Signature-Input"]
    assert wba.verify(ident.public_key, "https://b.example/", second) is True
    assert wba.verify(ident.public_key, "https://a.example/", second) is False
    # and a policy WITHOUT a signer strips what it was handed rather than forwarding it
    assert not any(k.lower() in eg._SIGNATURE_HEADERS for k in eg.EgressPolicy()._signed_for_hop(first, "https://b.example/"))


def test_the_escalation_identity_is_never_signed(no_default_signer):
    _ident, policy = _identity_and_policy()
    headers = policy._signed_for_hop({"User-Agent": eg.BROWSER_ESCALATION_USER_AGENT, "Signature": "stale"}, "https://www.example.com/x")
    assert not any(k.lower() in eg._SIGNATURE_HEADERS for k in headers)
    stripped = eg._without_signature({"signature-agent": "a", "Signature-Input": "b", "SIGNATURE": "c", "User-Agent": "u"})
    assert stripped == {"User-Agent": "u"}


def test_a_failing_signer_leaves_the_request_unsigned_not_unsent(no_default_signer):
    def boom(url):
        raise RuntimeError("no key")
    policy = eg.EgressPolicy(request_signer=boom)
    headers = policy._signed_for_hop({"User-Agent": eg.DEFAULT_USER_AGENT}, "https://www.example.com/x")
    assert headers == {"User-Agent": eg.DEFAULT_USER_AGENT}


def test_the_process_default_signer_is_used_by_a_policy_built_with_no_arguments(no_default_signer):
    ident = wba.Identity.generate()
    eg.set_default_request_signer(lambda url: ident.sign_request(url, agent=AGENT))
    headers = eg.EgressPolicy()._signed_for_hop({"User-Agent": eg.DEFAULT_USER_AGENT}, "https://www.example.com/x")
    assert wba.verify(ident.public_key, "https://www.example.com/x", headers) is True
    eg.set_default_request_signer(None)
    assert "Signature" not in eg.EgressPolicy()._signed_for_hop({"User-Agent": eg.DEFAULT_USER_AGENT}, "https://www.example.com/x")


class _FakeVault:
    def __init__(self):
        self.store: dict[str, str] = {}

    def get_secret(self, key_name, **_):
        if key_name not in self.store:
            raise KeyError(key_name)
        return self.store[key_name]

    def set_secret(self, key_name, secret_value, **_):
        self.store[key_name] = secret_value


def test_configure_installs_a_signer_backed_by_a_vault_held_seed(no_default_signer):
    vault = _FakeVault()
    cfg = SimpleNamespace(signature_agent=AGENT, signature_agent_format="string")
    ident = wba.configure(cfg, vault)
    assert ident is not None and wba.VAULT_SECRET_NAME in vault.store
    # the process signer is installed and signs as that identity
    headers = eg.EgressPolicy()._signed_for_hop({"User-Agent": eg.DEFAULT_USER_AGENT}, "https://www.example.com/x")
    assert wba.verify(ident.public_key, "https://www.example.com/x", headers) is True
    assert headers["Signature-Agent"] == '"https://agent.example"'
    # a second process finds the SAME identity in the vault
    again = wba.configure(cfg, vault)
    assert again is not None and again.keyid == ident.keyid
    # and switching the agent off removes the signer
    assert wba.configure(SimpleNamespace(signature_agent=None, signature_agent_format="string"), vault) is None
    assert "Signature" not in eg.EgressPolicy()._signed_for_hop({"User-Agent": eg.DEFAULT_USER_AGENT}, "https://www.example.com/x")


def test_configure_uses_the_dictionary_form_when_asked(no_default_signer):
    ident = wba.configure(SimpleNamespace(signature_agent=AGENT, signature_agent_format="dict"), _FakeVault())
    headers = eg.EgressPolicy()._signed_for_hop({"User-Agent": eg.DEFAULT_USER_AGENT}, "https://www.example.com/x")
    assert headers["Signature-Agent"] == 'sig1="https://agent.example"'
    assert wba.verify(ident.public_key, "https://www.example.com/x", headers) is True


@pytest.mark.asyncio
async def test_on_the_wire_each_redirect_hop_is_signed_and_the_escalation_retry_is_not(monkeypatch, no_default_signer):
    """The EFFECT on the request path, not the helper: two hops, two signatures,
    each verifying for its own authority; then a refused hop's escalation retry
    goes out under the browser identity with no signature at all."""
    ident, policy = _identity_and_policy()
    sent: list[tuple[str, dict]] = []

    async def fake_require(url):
        return SimpleNamespace(url=url, host=urlsplit(url).hostname, resolved_addresses=["203.0.113.10"])

    responses = iter([
        SimpleNamespace(status_code=302, headers={"location": "https://b.example/landing"}),
        SimpleNamespace(status_code=200, headers={}),
    ])

    async def fake_send(client, method, wire_url, request_kwargs, *, prefer_get, max_bytes=None):
        sent.append((wire_url, dict(request_kwargs.get("headers") or {})))
        return next(responses)

    monkeypatch.setattr(policy, "require", fake_require)
    monkeypatch.setattr(policy, "_send", fake_send)
    monkeypatch.setattr(policy, "_refusal_invites_a_browser", lambda method, response: False)
    response, final_url, escalated = await policy._request_tracked(None, "GET", "https://a.example/start")
    assert response.status_code == 200 and final_url == "https://b.example/landing" and escalated is False
    # resolve-then-pin: the wire URL carries the pinned address, the Host header
    # the logical host -- and the signature is over the LOGICAL authority.
    assert [urlsplit(u).hostname for u, _ in sent] == ["203.0.113.10", "203.0.113.10"]
    assert [h.get("Host") for _, h in sent] == ["a.example", "b.example"]
    assert wba.verify(ident.public_key, "https://a.example/start", sent[0][1]) is True
    assert wba.verify(ident.public_key, "https://b.example/landing", sent[1][1]) is True
    assert wba.verify(ident.public_key, "https://b.example/landing", sent[0][1]) is False

    # now a refusal that invites the browser identity: the retry is unsigned
    sent.clear()
    responses = iter([
        SimpleNamespace(status_code=403, headers={}),
        SimpleNamespace(status_code=200, headers={}),
    ])
    monkeypatch.setattr(policy, "_refusal_invites_a_browser", lambda method, response: response.status_code == 403)
    response, final_url, escalated = await policy._request_tracked(None, "GET", "https://c.example/page")
    assert response.status_code == 200 and escalated is True
    honest, retry = sent[0][1], sent[1][1]
    assert wba.verify(ident.public_key, "https://c.example/page", honest) is True
    assert eg._sent_user_agent(retry) == eg.BROWSER_ESCALATION_USER_AGENT
    assert not any(k.lower() in eg._SIGNATURE_HEADERS for k in retry)
