"""Web Bot Auth: RFC 9421 HTTP Message Signatures for Hydra's HONEST identity.

The wall trend is turning into a distribution channel: Cloudflare (and AWS WAF)
verify Ed25519 signatures on agent traffic and let a REGISTERED, signing agent
through where an anonymous one is challenged. Claude, ChatGPT and Perplexity
already sign. This module produces and verifies those signatures; `egress.py`
attaches them on the honest-identity path only -- never on the browser-mimicking
escalation retry, because signing a disguise would be worse than either alone.

Wire shape (draft-meunier-web-bot-auth-architecture-05 and Cloudflare's verifier
documentation, both read 2026-09-02):

    Signature-Agent: "https://agent.example"                # legacy sf-string, or
    Signature-Agent: sig1="https://agent.example"           # current sf-dictionary
    Signature-Input: sig1=("@authority" "signature-agent");created=...;keyid="...";
                     alg="ed25519";expires=...;nonce="...";tag="web-bot-auth"
    Signature: sig1=:<base64 of the 64-byte Ed25519 signature>:

Covered components: `@authority` (MUST) and `signature-agent` (MUST when the
header is sent; in the dictionary form the covered component is the member,
`"signature-agent";key="sig1"`). Parameters: created, expires (<= 24 h), keyid =
the base64url JWK SHA-256 thumbprint (RFC 7638; Ed25519 per RFC 8037 A.3),
alg="ed25519", nonce (64 random bytes, base64url), tag="web-bot-auth" exactly.

The public key is served as a JWKS (kty/crv/x/use) at
/.well-known/http-message-signatures-directory over HTTPS, media type
application/http-message-signatures-directory+json, and per
draft-meunier-http-message-signatures-directory-05 §5.2 the directory response
SHOULD carry its own signature: over `"@authority";req`, with created, expires,
keyid and tag="http-message-signatures-directory". Hosting that directory and
registering the agent with the verifier's operator are outside this module:
signing an unregistered key buys nothing at Cloudflare, so nothing here is on
by default -- `HydraConfig.signature_agent` names the origin and switches
signing on.

Only `cryptography` is used (already a base dependency); nothing new.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
import urllib.parse
from dataclasses import dataclass
from typing import Mapping

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

TAG = "web-bot-auth"
DIRECTORY_TAG = "http-message-signatures-directory"
ALG = "ed25519"
DIRECTORY_PATH = "/.well-known/http-message-signatures-directory"
DIRECTORY_MEDIA_TYPE = "application/http-message-signatures-directory+json"
#: Cloudflare's own example signs for one hour; the architecture draft caps at 24.
DEFAULT_TTL_S = 3600
MAX_TTL_S = 24 * 3600
#: Verifiers tolerate a little clock skew on `created`; five minutes is the
#: conventional allowance and what our own verifier applies.
CREATED_SKEW_S = 300
AGENT_FORMATS = ("string", "dict")

_AUTHORITY = '"@authority"'
_AUTHORITY_REQ = '"@authority";req'


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sf_string(value: str) -> str:
    """RFC 8941 sf-string: DQUOTE-delimited, with backslash and DQUOTE escaped."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sf_string_parse(text: str) -> str:
    text = text.strip()
    if len(text) < 2 or text[0] != '"' or text[-1] != '"':
        raise ValueError("not an sf-string")
    return text[1:-1].replace('\\"', '"').replace("\\\\", "\\")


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


def signature_agent_header(agent: str, *, label: str = "sig1", agent_format: str = "string") -> str:
    """The `Signature-Agent` header value in either wire form."""
    if agent_format not in AGENT_FORMATS:
        raise ValueError(f"agent_format must be one of {AGENT_FORMATS}")
    return f"{label}={_sf_string(agent)}" if agent_format == "dict" else _sf_string(agent)


def _agent_component(label: str, agent_format: str) -> str:
    # In the dictionary form the covered component is the MEMBER, keyed by label.
    return '"signature-agent"' if agent_format == "string" else f'"signature-agent";key={_sf_string(label)}'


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


def signature_base(url: str, agent: str | None, components: tuple[str, ...], params_serialized: str) -> str:
    """RFC 9421 §2.5 signature base for the components these profiles cover.

    One line per covered component, `"<identifier>": <value>`, then the
    `@signature-params` line whose value is the serialized Signature-Input
    member -- byte-for-byte what the verifier will reconstruct from the wire."""
    lines: list[str] = []
    for component in components:
        if component in (_AUTHORITY, _AUTHORITY_REQ):
            lines.append(f"{component}: {authority_of(url)}")
        elif component.startswith('"signature-agent"'):
            if agent is None:
                raise ValueError("signature-agent is covered but no agent was given")
            # The member value (dict form) and the whole value (string form) are
            # the same sf-string of the agent origin.
            lines.append(f"{component}: {_sf_string(agent)}")
        else:
            raise ValueError(f"unsupported covered component {component}")
    lines.append(f'"@signature-params": {params_serialized}')
    return "\n".join(lines)


def sign(
    private_key: Ed25519PrivateKey,
    url: str,
    *,
    agent: str,
    label: str = "sig1",
    ttl_s: int = DEFAULT_TTL_S,
    now: int | None = None,
    nonce: str | None = None,
    agent_format: str = "string",
) -> dict[str, str]:
    """The three Web Bot Auth headers for ONE request to *url*.

    Signed over `@authority` and `signature-agent`, so a request to another
    authority (a redirect hop) needs its own signature -- the caller re-signs
    per hop. `ttl_s` is clamped to the draft's 24-hour ceiling."""
    if agent_format not in AGENT_FORMATS:
        raise ValueError(f"agent_format must be one of {AGENT_FORMATS}")
    created = int(time.time()) if now is None else int(now)
    ttl = max(1, min(int(ttl_s), MAX_TTL_S))
    nonce = nonce or _b64url(os.urandom(64))
    keyid = jwk_thumbprint(public_jwk(private_key.public_key()))
    components = (_AUTHORITY, _agent_component(label, agent_format))
    params = SignatureParams(label, components, created, created + ttl, keyid, nonce)
    serialized = params.serialize()
    signature = private_key.sign(signature_base(url, agent, components, serialized).encode("utf-8"))
    return {
        "Signature-Agent": signature_agent_header(agent, label=label, agent_format=agent_format),
        "Signature-Input": f"{label}={serialized}",
        "Signature": f"{label}=:{base64.b64encode(signature).decode('ascii')}:",
    }


def sign_directory(
    private_key: Ed25519PrivateKey,
    agent: str,
    *,
    label: str = "sig1",
    ttl_s: int = DEFAULT_TTL_S,
    now: int | None = None,
) -> dict[str, str]:
    """The directory RESPONSE's own signature (directory draft §5.2): over the
    request's authority (`"@authority";req`, the origin the directory is served
    from), with created, expires, keyid and tag="http-message-signatures-directory"."""
    created = int(time.time()) if now is None else int(now)
    ttl = max(1, min(int(ttl_s), MAX_TTL_S))
    keyid = jwk_thumbprint(public_jwk(private_key.public_key()))
    params = SignatureParams(label, (_AUTHORITY_REQ,), created, created + ttl, keyid, nonce=None, alg=None, tag=DIRECTORY_TAG)
    serialized = params.serialize()
    signature = private_key.sign(signature_base(agent, None, (_AUTHORITY_REQ,), serialized).encode("utf-8"))
    return {
        "Signature-Input": f"{label}={serialized}",
        "Signature": f"{label}=:{base64.b64encode(signature).decode('ascii')}:",
    }


_COMPONENT_RE = re.compile(r'"[^"]+"(?:;key="[^"]+"|;req)?')
_PARAM_RE = re.compile(r';([a-z]+)=("(?:[^"\\]|\\.)*"|-?\d+)')


def _parse_signature_input(value: str) -> tuple[str, tuple[str, ...], dict[str, str], str] | None:
    label, sep, params_serialized = value.partition("=")
    if not sep or not params_serialized.startswith("("):
        return None
    close = params_serialized.find(")")
    if close < 0:
        return None
    components = tuple(_COMPONENT_RE.findall(params_serialized[1:close]))
    params = dict(_PARAM_RE.findall(params_serialized[close + 1:]))
    return label.strip(), components, params, params_serialized


def _within_window(params: dict[str, str], now: int | None) -> bool:
    try:
        created, expires = int(params["created"]), int(params["expires"])
    except (KeyError, ValueError):
        return False
    moment = int(time.time()) if now is None else int(now)
    return created - CREATED_SKEW_S <= moment <= expires


def _signature_bytes(signature_header: str, label: str) -> bytes | None:
    sig_label, _, sig_value = signature_header.partition("=")
    if sig_label.strip() != label or not (sig_value.startswith(":") and sig_value.endswith(":")):
        return None
    try:
        return base64.b64decode(sig_value[1:-1], validate=True)
    except Exception:  # noqa: BLE001 - malformed is "not verified"
        return None


def verify(public_key: Ed25519PublicKey, url: str, headers: Mapping[str, str], *, now: int | None = None) -> bool:
    """Verify one Web Bot Auth REQUEST signature the way a receiving verifier
    does: rebuild the base from the WIRE (the raw Signature-Input member value,
    not a re-serialization), check tag/alg/window and that the Signature-Agent
    header is in the form the covered component names, then the signature."""
    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    signature_input = lower.get("signature-input")
    signature = lower.get("signature")
    agent_header = lower.get("signature-agent")
    if not (signature_input and signature and agent_header):
        return False
    parsed = _parse_signature_input(signature_input)
    if parsed is None:
        return False
    label, components, params, params_serialized = parsed
    try:
        if _sf_string_parse(params["tag"]) != TAG or _sf_string_parse(params["alg"]) != ALG:
            return False
    except (KeyError, ValueError):
        return False
    if not _within_window(params, now):
        return False
    agent_components = [c for c in components if c.startswith('"signature-agent"')]
    if _AUTHORITY not in components or len(agent_components) != 1:
        return False
    dictionary_form = ";key=" in agent_components[0]
    header_is_string = agent_header.lstrip().startswith('"')
    # The header must be in the form the covered component names: a dictionary
    # member cannot be taken from an sf-string, nor a whole sf-string from a
    # dictionary. A verifier that accepted either would sign off on a header it
    # never actually read.
    if dictionary_form == header_is_string:
        return False
    try:
        if header_is_string:
            agent = _sf_string_parse(agent_header)
        else:
            member_label, _, member_value = agent_header.partition("=")
            if member_label.strip() != label or f';key={_sf_string(label)}' not in agent_components[0]:
                return False
            agent = _sf_string_parse(member_value)
    except ValueError:
        return False
    raw = _signature_bytes(signature, label)
    if raw is None:
        return False
    try:
        public_key.verify(raw, signature_base(url, agent, components, params_serialized).encode("utf-8"))
    except Exception:  # noqa: BLE001 - any failure is "not verified"
        return False
    return True


def verify_directory(public_key: Ed25519PublicKey, agent: str, headers: Mapping[str, str], *, now: int | None = None) -> bool:
    """Verify a hosted directory response's own signature (directory draft §5.2)."""
    lower = {str(k).lower(): str(v) for k, v in headers.items()}
    signature_input = lower.get("signature-input")
    signature = lower.get("signature")
    if not (signature_input and signature):
        return False
    parsed = _parse_signature_input(signature_input)
    if parsed is None:
        return False
    label, components, params, params_serialized = parsed
    try:
        if _sf_string_parse(params["tag"]) != DIRECTORY_TAG:
            return False
    except (KeyError, ValueError):
        return False
    if components != (_AUTHORITY_REQ,) or not _within_window(params, now):
        return False
    raw = _signature_bytes(signature, label)
    if raw is None:
        return False
    try:
        public_key.verify(raw, signature_base(agent, None, components, params_serialized).encode("utf-8"))
    except Exception:  # noqa: BLE001
        return False
    return True


class Identity:
    """Hydra's signing identity: one Ed25519 key.

    Created from a 32-byte seed the H6 vault holds (never plaintext on disk),
    or generated. Exposes the public JWK, its thumbprint (the `keyid` every
    signature carries) and the JWKS body the operator hosts at DIRECTORY_PATH."""

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._key = private_key
        self.public_jwk = public_jwk(private_key.public_key())
        self.keyid = jwk_thumbprint(self.public_jwk)

    @classmethod
    def generate(cls) -> "Identity":
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_seed(cls, seed: bytes) -> "Identity":
        if len(seed) != 32:
            raise ValueError("an Ed25519 seed is exactly 32 bytes")
        return cls(Ed25519PrivateKey.from_private_bytes(seed))

    def seed(self) -> bytes:
        return self._key.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
        )

    @property
    def public_key(self) -> Ed25519PublicKey:
        return self._key.public_key()

    def sign_request(self, url: str, *, agent: str, **kwargs) -> dict[str, str]:
        return sign(self._key, url, agent=agent, **kwargs)

    def jwks(self) -> dict[str, list[dict[str, str]]]:
        """The directory body: kty/crv/x/use per key -- no private member, ever."""
        return {"keys": [dict(self.public_jwk)]}

    def directory_response(self, agent: str, *, now: int | None = None, ttl_s: int = DEFAULT_TTL_S) -> tuple[bytes, dict[str, str]]:
        """Body + headers for the hosted directory. The verifier fetches it over
        HTTPS at DIRECTORY_PATH on the Signature-Agent origin; the response
        carries its own signature (§5.2) made with the same key. Serve these
        verbatim; nothing here is on by default."""
        body = json.dumps(self.jwks(), separators=(",", ":")).encode("utf-8")
        headers = {"Content-Type": DIRECTORY_MEDIA_TYPE}
        headers.update(sign_directory(self._key, agent, now=now, ttl_s=ttl_s))
        return body, headers


# --------------------------------------------------------------------------
# Wiring: the identity lives in the vault; the SDK installs the process signer.
# --------------------------------------------------------------------------
import logging  # noqa: E402

logger = logging.getLogger(__name__)

#: The vault entry holding the Ed25519 seed (base64url). The vault encrypts at
#: rest and never writes plaintext, which is the whole reason the seed lives
#: there rather than in a file beside the config.
VAULT_SECRET_NAME = "web_bot_auth_ed25519_seed"


def load_or_create_identity(vault) -> Identity:
    """The identity from the vault's seed, or a new one persisted there.

    A seed that cannot be read back is replaced -- and said so -- rather than
    crashing the SDK; a vault that refuses to persist leaves a per-process
    identity, also said so, because signing with a key nobody can look up is
    harmless while failing to start is not."""
    seed_text = None
    try:
        seed_text = vault.get_secret(VAULT_SECRET_NAME)
    except Exception:  # noqa: BLE001 - KeyError when absent; anything else is "absent" too
        seed_text = None
    if seed_text:
        try:
            return Identity.from_seed(_b64url_decode(str(seed_text)))
        except Exception:  # noqa: BLE001
            logger.warning("web bot auth: the stored seed is unusable; generating a new identity")
    identity = Identity.generate()
    try:
        vault.set_secret(VAULT_SECRET_NAME, _b64url(identity.seed()))
    except Exception as exc:  # noqa: BLE001
        logger.warning("web bot auth: could not persist the seed (%s); identity is per-process", type(exc).__name__)
    return identity


def configure(config, vault) -> Identity | None:
    """Install the process-wide request signer when an agent origin is
    configured; remove it when not. Returns the identity, or None when off."""
    from . import egress

    agent = str(getattr(config, "signature_agent", None) or "").strip().rstrip("/")
    if not agent:
        egress.set_default_request_signer(None)
        return None
    agent_format = str(getattr(config, "signature_agent_format", "string") or "string").lower()
    if agent_format not in AGENT_FORMATS:
        logger.warning("web bot auth: unknown signature_agent_format %r; using 'string'", agent_format)
        agent_format = "string"
    identity = load_or_create_identity(vault)

    def _sign_for(url: str) -> dict[str, str]:
        return identity.sign_request(url, agent=agent, agent_format=agent_format)

    egress.set_default_request_signer(_sign_for)
    logger.info("web bot auth: signing as %s (keyid %s, %s form)", agent, identity.keyid, agent_format)
    return identity
