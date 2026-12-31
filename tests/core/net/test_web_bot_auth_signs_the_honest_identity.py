"""Web Bot Auth: the signature is what the drafts and Cloudflare's verifier read.

Pinned 2026-09-02 from draft-meunier-web-bot-auth-architecture-05 and
Cloudflare's Web Bot Auth documentation. The thumbprint vector is RFC 8037
Appendix A.3 -- the one published Ed25519 JWK thumbprint -- so canonicalization
is checked against a number we did not produce.
"""
from __future__ import annotations

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hydra_aci.core.net import signature as wba


def test_the_rfc_8037_thumbprint_vector():
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo"}
    assert wba.jwk_thumbprint(jwk) == "kPrK_qmxVWaYVA9wwBF6Iuo3vVzz7TxHCTwXBygrS4k"


def test_the_public_jwk_is_the_directorys_shape_and_never_private():
    jwk = wba.public_jwk(Ed25519PrivateKey.generate().public_key())
    assert set(jwk) == {"kty", "crv", "x", "use"}
    assert (jwk["kty"], jwk["crv"], jwk["use"]) == ("OKP", "Ed25519", "sig")
    # `use` never enters the thumbprint (RFC 7638: required members only)
    assert wba.jwk_thumbprint({k: v for k, v in jwk.items() if k != "use"}) == wba.jwk_thumbprint(jwk)


def test_authority_drops_default_ports_and_lowercases():
    assert wba.authority_of("https://WWW.Example.com/x") == "www.example.com"
    assert wba.authority_of("https://www.example.com:443/x") == "www.example.com"
    assert wba.authority_of("http://www.example.com:80/x") == "www.example.com"
    assert wba.authority_of("https://www.example.com:8443/x") == "www.example.com:8443"
