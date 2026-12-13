from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Mapping, Optional
from urllib.parse import urlsplit, urlunsplit


class ChallengeKind(StrEnum):
    RECAPTCHA_V2 = "recaptcha_v2"
    RECAPTCHA_V3 = "recaptcha_v3"
    RECAPTCHA_ENTERPRISE_V2 = "recaptcha_enterprise_v2"
    RECAPTCHA_ENTERPRISE_V3 = "recaptcha_enterprise_v3"
    HCAPTCHA = "hcaptcha"
    TURNSTILE = "turnstile"
    ARKOSE = "arkose"
    GEETEST_V3 = "geetest_v3"
    GEETEST_V4 = "geetest_v4"
    AWS_WAF = "aws_waf"
    DATADOME = "datadome"
    CLOUDFLARE_MANAGED = "cloudflare_managed"
    IMAGE_TO_TEXT = "image_to_text"
    MFA_TOTP = "mfa_totp"
    MFA_OTP = "mfa_otp"
    WEBAUTHN = "webauthn"
    THREE_DS = "three_ds"
    UNKNOWN = "unknown"

    @property
    def is_captcha(self) -> bool:
        return self not in {
            self.MFA_TOTP,
            self.MFA_OTP,
            self.WEBAUTHN,
            self.THREE_DS,
            self.UNKNOWN,
        }


class DetectionStatus(StrEnum):
    """First node of the §2A.8 typed detection progression.

    Distinguishes a page whose typed detector ran and found no blocking signal
    (``CLEAR``) from one where the detector could not run at all
    (``INDETERMINATE`` -- adapter incapability), so the router can trust a
    real CLEAR verdict instead of always falling back to a broad selector sweep.
    """

    CLEAR = "clear"
    PRESENT = "present"
    INDETERMINATE = "indeterminate"


def sanitize_page_url(value: str) -> str:
    """Return a stable public URL with userinfo, query, and fragment removed."""
    parsed = urlsplit(str(value or ""))
    hostname = parsed.hostname or ""
    if not parsed.scheme or not hostname:
        return ""
    if parsed.port is not None:
        hostname = f"{hostname}:{parsed.port}"
    return urlunsplit((parsed.scheme.lower(), hostname.lower(), parsed.path or "/", "", ""))


def private_provider_url(value: str) -> str:
    """Normalize a provider URL while retaining challenge-bound query data."""
    parsed = urlsplit(str(value or ""))
    hostname = parsed.hostname or ""
    if not parsed.scheme or not hostname:
        return ""
    if parsed.port is not None:
        hostname = f"{hostname}:{parsed.port}"
    return urlunsplit(
        (
            parsed.scheme.lower(),
            hostname.lower(),
            parsed.path or "/",
            parsed.query,
            "",
        )
    )


def origin_for_url(value: str) -> str:
    parsed = urlsplit(value)
    return urlunsplit((parsed.scheme, parsed.netloc, "", "", "")) if parsed.netloc else ""


@dataclass(frozen=True)
class ChallengeDescriptor:
    """Private challenge description with an explicitly redacted public view."""

    kind: ChallengeKind
    page_url: str
    provider_url: Optional[str] = field(default=None, repr=False, compare=False)
    site_key: Optional[str] = None
    action: Optional[str] = None
    enterprise: bool = False
    invisible: bool = False
    proxy_required: bool = False
    parameters: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)
    origin: str = field(init=False)

    def __post_init__(self) -> None:
        provider_url = private_provider_url(self.provider_url or self.page_url)
        clean_url = sanitize_page_url(self.page_url)
        object.__setattr__(self, "page_url", clean_url)
        object.__setattr__(self, "provider_url", provider_url)
        object.__setattr__(self, "origin", origin_for_url(clean_url))
        object.__setattr__(self, "parameters", MappingProxyType(dict(self.parameters)))

    def public_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "page_url": self.page_url,
            "origin": self.origin,
            "site_key": self.site_key,
            "action": self.action,
            "enterprise": self.enterprise,
            "invisible": self.invisible,
            "proxy_required": self.proxy_required,
            "private_parameter_names": sorted(str(key) for key in self.parameters),
        }


@dataclass(frozen=True)
class DetectionResult:
    """Typed outcome of a single H7 detection pass (§2A.8 spine node)."""

    status: DetectionStatus
    descriptor: Optional[ChallengeDescriptor] = None


@dataclass(frozen=True)
class SolutionMaterial:
    """Short-lived plaintext handed directly to Head 5, never serialized."""

    values: Mapping[str, str] = field(repr=False)
    user_agent: Optional[str] = field(default=None, repr=False)


class SolutionLease:
    """One-shot, redacted container for provider-returned solution material."""

    __slots__ = ("provider", "task_id", "_values", "_user_agent", "_consumed")

    def __init__(
        self,
        *,
        provider: str,
        task_id: str,
        values: Mapping[str, str],
        user_agent: Optional[str] = None,
    ) -> None:
        self.provider = str(provider)
        self.task_id = str(task_id)
        self._values = {
            str(name): bytearray(str(value).encode("utf-8"))
            for name, value in values.items()
            if value is not None and str(value)
        }
        self._user_agent = bytearray(str(user_agent).encode("utf-8")) if user_agent else None
        self._consumed = False

    def __repr__(self) -> str:
        return (
            f"SolutionLease(provider={self.provider!r}, task_id={self.task_id!r}, "
            f"value_names={sorted(self._values)!r}, "
            f"has_user_agent={self._user_agent is not None}, consumed={self._consumed})"
        )

    @staticmethod
    def _zero(value: bytearray) -> None:
        for index in range(len(value)):
            value[index] = 0

    def public_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "task_id": self.task_id,
            "value_names": sorted(self._values),
            "has_user_agent": self._user_agent is not None,
            "consumed": self._consumed,
        }

    def consume(self) -> SolutionMaterial:
        if self._consumed:
            raise RuntimeError("Challenge solution was already consumed.")
        values = {name: bytes(value).decode("utf-8") for name, value in self._values.items()}
        user_agent = bytes(self._user_agent).decode("utf-8") if self._user_agent is not None else None
        self.purge()
        return SolutionMaterial(MappingProxyType(values), user_agent)

    async def consume_with_vault(
        self,
        vault: Any,
        callback: Callable[[SolutionMaterial], Awaitable[Any]],
    ) -> Any:
        """Consume this lease through H6 and expose only the callback result."""
        if self._consumed:
            raise RuntimeError("Challenge solution was already consumed.")
        self._consumed = True

        async def invoke(
            values: Mapping[str, str],
            user_agent: Optional[str],
        ) -> Any:
            return await callback(SolutionMaterial(values, user_agent))

        try:
            return await vault.use_transient_secret_bundle_async(
                self._values,
                self._user_agent,
                invoke,
            )
        finally:
            self.purge()

    def purge(self) -> None:
        for value in self._values.values():
            self._zero(value)
        self._values.clear()
        if self._user_agent is not None:
            self._zero(self._user_agent)
            self._user_agent = None
        self._consumed = True

    def __del__(self) -> None:  # pragma: no cover - best-effort process hygiene
        try:
            self.purge()
        except Exception:
            pass
