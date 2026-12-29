"""The agent identity: Web Bot Auth with a persisted key (§16.2; SAF-18, SAF-19).

Follows draft-ietf-webbotauth-httpsig-protocol-01 (29 Oct 2026):
``Signature-Agent`` is a dictionary member naming the key directory URL, and the
signature covers ``@authority``, ``@method``, ``@path`` and that member, so a
copied signature cannot be replayed on another request. Cloudflare's verifier
still rejects the dictionary form (checked 26 Dec 2026), so
``agent_format="string"`` sends the legacy form. Requests in the person's session
are never signed, and nothing is signed without a directory URL.

The first Hydra's JWK, thumbprint and serialisation code is reused; its key was
regenerated on every start. This one is stored once, readable by the owner only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import time
import urllib.parse
from typing import Literal

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ...web_bot_auth import (DIRECTORY_MEDIA_TYPE, DIRECTORY_TAG, TAG, SignatureParams, _sf_string, authority_of,
                             jwk_thumbprint, public_jwk)
from ..ports import PublicKeyInfo
from ..schema import IdentityMode, constants

__all__ = ["AgentIdentity"]

_NONCE_BYTES = 64


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class AgentIdentity:
    """:class:`hydra_aci.core.ports.IdentityProvider` over one Ed25519 key."""

    def __init__(self, key: Ed25519PrivateKey, *, directory_url: str | None = None,
                 agent_format: Literal["dictionary", "string"] = "dictionary",
                 ttl_s: int = constants.WEB_BOT_AUTH_LIFETIME_S) -> None:
        if directory_url is not None and urllib.parse.urlsplit(directory_url).scheme != "https":
            raise ValueError("the key directory URL must be https")
        if agent_format not in ("dictionary", "string"):
            raise ValueError("agent_format is 'dictionary' or 'string'")
        self._key = key
        self.directory_url = directory_url
        self.agent_format = agent_format
        self.ttl_s = max(1, min(int(ttl_s), 24 * 3600))
        self.jwk = public_jwk(key.public_key())
        self.keyid = jwk_thumbprint(self.jwk)

    @classmethod
    def from_seed(cls, seed: bytes, **options: object) -> AgentIdentity:
        return cls(Ed25519PrivateKey.from_private_bytes(seed), **options)  # type: ignore[arg-type]

    @classmethod
    def load_or_create(cls, path: str | os.PathLike[str], **options: object) -> AgentIdentity:
        """The key stored at ``path`` (created 0600 on first use).

        A key file others can read, or an unusable one, raises: silently
        replacing it would change the identity sites know.
        """

        path = os.fspath(path)
        try:
            descriptor = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            key = Ed25519PrivateKey.generate()
            seed = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                     serialization.NoEncryption())
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            try:
                # O_EXCL: never replaces a key another process just wrote.
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return cls.load_or_create(path, **options)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(seed)
                handle.flush()
                os.fsync(handle.fileno())
            return cls(key, **options)  # type: ignore[arg-type]
        with os.fdopen(descriptor, "rb") as handle:
            mode = os.fstat(handle.fileno()).st_mode
            if os.name == "posix" and stat.S_IMODE(mode) & 0o077:
                raise PermissionError(f"the signing key {path} is readable by others; chmod 600")
            seed = handle.read()
        if len(seed) != 32:
            raise ValueError(f"the signing key file {path} is not a 32-byte seed")
        return cls.from_seed(seed, **options)

    def public_key_info(self) -> PublicKeyInfo:
        return PublicKeyInfo(public_key=self.jwk["x"], directory_url=self.directory_url)

    def sign(self, method: str, url: str, *, label: str = "sig1", now: int | None = None,
             nonce: str | None = None, components: tuple[str, ...] | None = None) -> dict[str, str]:
        """The three signature headers for one request; ``{}`` without a directory."""

        if self.directory_url is None:
            return {}
        created = int(time.time()) if now is None else now
        nonce = nonce or _b64(os.urandom(_NONCE_BYTES))
        agent_component = (f'"signature-agent";key={_sf_string(label)}' if self.agent_format == "dictionary"
                           else '"signature-agent"')
        covered = components or ('"@authority"', '"@method"', '"@path"', agent_component)
        parts = urllib.parse.urlsplit(url)
        values = {'"@authority"': authority_of(url), '"@method"': method.upper(), '"@path"': parts.path or "/",
                  agent_component: _sf_string(self.directory_url)}
        params = SignatureParams(label, covered, created, created + self.ttl_s, self.keyid, nonce,
                                 tag=TAG).serialize()
        base = "\n".join([f"{c}: {values[c]}" for c in covered] + [f'"@signature-params": {params}'])
        signature = self._key.sign(base.encode("utf-8"))
        agent = (f"{label}={_sf_string(self.directory_url)}" if self.agent_format == "dictionary"
                 else _sf_string(self.directory_url))
        return {"Signature-Agent": agent, "Signature-Input": f"{label}={params}",
                "Signature": f"{label}=:{_b64(signature)}:"}

    def headers_for(self, identity: IdentityMode, method: str, url: str) -> dict[str, str]:
        """For the fetcher and the browser's request interception: the person's
        session is never signed as the agent."""

        return self.sign(method, url) if identity is IdentityMode.AGENT else {}

    def directory(self, *, now: int | None = None, label: str = "binding",
                  expires_in_s: int = 24 * 3600) -> tuple[bytes, dict[str, str]]:
        """Body and headers to serve at the directory URL, with the draft's
        possession proof (``@authority;req`` and ``content-digest``)."""

        if self.directory_url is None:
            raise ValueError("no directory URL configured")
        entry = {"kty": "OKP", "crv": "Ed25519", "kid": self.keyid, "x": self.jwk["x"], "use": "sig"}
        body = json.dumps({"keys": [entry]}, separators=(",", ":")).encode("utf-8")
        digest = f"sha-256=:{_b64(hashlib.sha256(body).digest())}:"
        created = int(time.time()) if now is None else now
        covered = '("@authority";req "content-digest")'
        params = (f"{covered};created={created};expires={created + expires_in_s};keyid={_sf_string(self.keyid)};"
                  f"tag={_sf_string(DIRECTORY_TAG)}")
        base = (f'"@authority";req: {authority_of(self.directory_url)}\n"content-digest": {digest}\n'
                f'"@signature-params": {params}')
        signature = self._key.sign(base.encode("utf-8"))
        return body, {"Content-Type": DIRECTORY_MEDIA_TYPE, "Content-Digest": digest,
                      "Signature-Input": f"{label}={params}", "Signature": f"{label}=:{_b64(signature)}:",
                      "Cache-Control": "max-age=86400"}
