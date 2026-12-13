"""Web Bot Auth: the signature is what the drafts and Cloudflare's verifier read.

Pinned 2026-09-02 from draft-meunier-web-bot-auth-architecture-05 and
Cloudflare's Web Bot Auth documentation. The thumbprint vector is RFC 8037
Appendix A.3 -- the one published Ed25519 JWK thumbprint -- so canonicalization
is checked against a number we did not produce.
"""
from __future__ import annotations

import base64

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hydra_aci import web_bot_auth as wba

AGENT = "https://agent.example"
URL = "https://www.example.com/search?q=mugs"


def test_the_rfc_8037_thumbprint_vector():
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo"}
    assert wba.jwk_thumbprint(jwk) == "kPrK_qmxVWaYVA9wwBF6Iuo3vVzz7TxHCTwXBygrS4k"


def test_the_public_jwk_is_the_directorys_shape_and_never_private():
    ident = wba.Identity.generate()
    assert set(ident.public_jwk) == {"kty", "crv", "x", "use"}
    assert ident.public_jwk["kty"] == "OKP" and ident.public_jwk["crv"] == "Ed25519" and ident.public_jwk["use"] == "sig"
    assert "d" not in ident.public_jwk
    assert ident.jwks() == {"keys": [ident.public_jwk]}
    # `use` never enters the thumbprint (RFC 7638: required members only)
    assert wba.jwk_thumbprint({k: v for k, v in ident.public_jwk.items() if k != "use"}) == ident.keyid


def test_authority_drops_default_ports_and_lowercases():
    assert wba.authority_of("https://WWW.Example.com/x") == "www.example.com"
    assert wba.authority_of("https://www.example.com:443/x") == "www.example.com"
    assert wba.authority_of("http://www.example.com:80/x") == "www.example.com"
    assert wba.authority_of("https://www.example.com:8443/x") == "www.example.com:8443"


def test_the_headers_have_the_documented_shape():
    key = Ed25519PrivateKey.generate()
    h = wba.sign(key, URL, agent=AGENT, now=1735689600, ttl_s=3600, nonce="n0nce")
    assert set(h) == {"Signature-Agent", "Signature-Input", "Signature"}
    assert h["Signature-Agent"] == '"https://agent.example"'
    keyid = wba.jwk_thumbprint(wba.public_jwk(key.public_key()))
    assert h["Signature-Input"] == (
        'sig1=("@authority" "signature-agent");created=1735689600'
        f';keyid="{keyid}";alg="ed25519";expires=1735693200;nonce="n0nce";tag="web-bot-auth"'
    )
    assert h["Signature"].startswith("sig1=:") and h["Signature"].endswith(":")
    assert len(base64.b64decode(h["Signature"][6:-1])) == 64


def test_the_signature_base_is_exactly_the_documented_lines():
    keyid = "kPrK_qmxVWaYVA9wwBF6Iuo3vVzz7TxHCTwXBygrS4k"
    params = wba.SignatureParams("sig1", ('"@authority"', '"signature-agent"'), 1735689600, 1735693200, keyid, "n0nce")
    base = wba.signature_base(URL, AGENT, params.components, params.serialize())
    assert base == (
        '"@authority": www.example.com\n'
        '"signature-agent": "https://agent.example"\n'
        '"@signature-params": ("@authority" "signature-agent");created=1735689600'
        f';keyid="{keyid}";alg="ed25519";expires=1735693200;nonce="n0nce";tag="web-bot-auth"'
    )


def test_a_signature_verifies_and_a_tampered_one_does_not():
    key = Ed25519PrivateKey.generate()
    h = wba.sign(key, URL, agent=AGENT, now=1735689600)
    assert wba.verify(key.public_key(), URL, h, now=1735689700) is True
    # another authority: the redirect hop must be re-signed, this signature is not it
    assert wba.verify(key.public_key(), "https://other.example/search", h, now=1735689700) is False
    # expired
    assert wba.verify(key.public_key(), URL, h, now=1735689600 + 3601) is False
    # created in the future beyond skew
    assert wba.verify(key.public_key(), URL, h, now=1735689600 - 600) is False
    # another key
    assert wba.verify(Ed25519PrivateKey.generate().public_key(), URL, h, now=1735689700) is False
    # a flipped signature byte
    bad = dict(h)
    raw = bytearray(base64.b64decode(h["Signature"][6:-1]))
    raw[0] ^= 0x01
    bad["Signature"] = "sig1=:" + base64.b64encode(bytes(raw)).decode() + ":"
    assert wba.verify(key.public_key(), URL, bad, now=1735689700) is False


def test_the_wrong_tag_or_alg_is_refused():
    key = Ed25519PrivateKey.generate()
    h = wba.sign(key, URL, agent=AGENT, now=1735689600)
    wrong = dict(h)
    wrong["Signature-Input"] = h["Signature-Input"].replace('tag="web-bot-auth"', 'tag="other"')
    assert wba.verify(key.public_key(), URL, wrong, now=1735689700) is False


def test_the_dictionary_form_covers_the_member_and_verifies():
    key = Ed25519PrivateKey.generate()
    h = wba.sign(key, URL, agent=AGENT, now=1735689600, agent_format="dict")
    assert h["Signature-Agent"] == 'sig1="https://agent.example"'
    assert h["Signature-Input"].startswith('sig1=("@authority" "signature-agent";key="sig1");created=')
    assert wba.verify(key.public_key(), URL, h, now=1735689700) is True
    # and the string-form verifier path is not fooled into accepting the other header shape
    assert wba.verify(key.public_key(), URL, {**h, "Signature-Agent": '"https://agent.example"'}, now=1735689700) is False


def test_ttl_is_clamped_to_the_drafts_ceiling():
    key = Ed25519PrivateKey.generate()
    h = wba.sign(key, URL, agent=AGENT, now=0, ttl_s=10 * 24 * 3600)
    assert ";expires=86400;" in h["Signature-Input"]


def test_each_signature_carries_a_fresh_64_byte_nonce():
    key = Ed25519PrivateKey.generate()
    a = wba.sign(key, URL, agent=AGENT)["Signature-Input"]
    b = wba.sign(key, URL, agent=AGENT)["Signature-Input"]
    assert a != b
    nonce = a.split('nonce="', 1)[1].split('"', 1)[0]
    assert len(wba._b64url_decode(nonce)) == 64


def test_an_identity_round_trips_through_its_seed():
    ident = wba.Identity.generate()
    seed = ident.seed()
    assert len(seed) == 32
    again = wba.Identity.from_seed(seed)
    assert again.keyid == ident.keyid and again.public_jwk == ident.public_jwk
    with pytest.raises(ValueError):
        wba.Identity.from_seed(b"short")


def test_the_directory_response_is_signed_per_the_directory_draft():
    """§5.2: over `"@authority";req`, with created/expires/keyid and
    tag="http-message-signatures-directory" -- not a request signature."""
    ident = wba.Identity.generate()
    body, headers = ident.directory_response(AGENT, now=1735689600)
    assert headers["Content-Type"] == "application/http-message-signatures-directory+json"
    assert b'"d"' not in body and b'"use":"sig"' in body
    assert headers["Signature-Input"] == (
        f'sig1=("@authority";req);created=1735689600;keyid="{ident.keyid}";expires=1735693200'
        ';tag="http-message-signatures-directory"'
    )
    assert "Signature-Agent" not in headers
    assert wba.verify_directory(ident.public_key, AGENT, headers, now=1735689700) is True
    assert wba.verify_directory(ident.public_key, "https://other.example", headers, now=1735689700) is False
    # a request verifier must not accept the directory's signature as a request signature
    assert wba.verify(ident.public_key, AGENT + wba.DIRECTORY_PATH, {**headers, "Signature-Agent": '"x"'}, now=1735689700) is False
