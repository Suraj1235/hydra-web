"""The Web Bot Auth primitives :mod:`.identity` signs with: the JWK, its thumbprint and the signature parameters.

RFC 9421 HTTP Message Signatures; RFC 7638 and RFC 8037 A.3 for the thumbprint.
"""

from __future__ import annotations

import base64
import hashlib
import json
import urllib.parse
from dataclasses import dataclass
from typing import Mapping

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

TAG = "web-bot-auth"
ALG = "ed25519"
DIRECTORY_TAG = "http-message-signatures-directory"
ALG = "ed25519"
DIRECTORY_MEDIA_TYPE = "application/http-message-signatures-directory+json"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _sf_string(value: str) -> str:
    """RFC 8941 sf-string: DQUOTE-delimited, with backslash and DQUOTE escaped."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def public_jwk(public_key: Ed25519PublicKey) -> dict[str, str]:
    """The public key as the directory's JWK: kty/crv/x plus use=sig, never a
    private member."""
    raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"kty": "OKP", "crv": "Ed25519", "x": _b64url(raw), "use": "sig"}


def jwk_thumbprint(jwk: Mapping[str, str]) -> str:
    """RFC 7638 thumbprint: REQUIRED members only, lexicographic, no whitespace,
    UTF-8, SHA-256, base64url without padding. For Ed25519 the members are
    crv, kty, x (RFC 8037 Appendix A.3); `use`/`kid` never enter the hash."""
    canonical = json.dumps(
        {"crv": jwk["crv"], "kty": jwk["kty"], "x": jwk["x"]},
        separators=(",", ":"), sort_keys=True, ensure_ascii=True,
    )
    return _b64url(hashlib.sha256(canonical.encode("utf-8")).digest())


def authority_of(url: str) -> str:
    """RFC 9421 `@authority`: lowercased host, port only when not the default."""
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host:
        raise ValueError(f"no authority in {url!r}")
    port = parts.port
    default = {"http": 80, "https": 443}.get(parts.scheme.lower())
    return host if port is None or port == default else f"{host}:{port}"


@dataclass(frozen=True)
class SignatureParams:
    """The `@signature-params` of one signature; serializes to the exact
    Signature-Input member value, which is also the last line of the base.

    A request signature carries created, keyid, alg, expires, nonce, tag; the
    directory's signature carries created, expires, keyid, tag (§5.2 of the
    directory draft names those four). `alg`/`nonce` of None are omitted."""

    label: str
    components: tuple[str, ...]
    created: int
    expires: int
    keyid: str
    nonce: str | None = None
    alg: str | None = ALG
    tag: str = TAG

    def serialize(self) -> str:
        out = f"({' '.join(self.components)});created={self.created};keyid={_sf_string(self.keyid)}"
        if self.alg:
            out += f";alg={_sf_string(self.alg)}"
        out += f";expires={self.expires}"
        if self.nonce:
            out += f";nonce={_sf_string(self.nonce)}"
        return out + f";tag={_sf_string(self.tag)}"
