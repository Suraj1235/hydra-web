"""Detect credentials and personal values that must never be stored or shared.

Why both name and shape rules, and why exact names: the first Hydra let
``x-api-key``, ``private_key`` and ``bearer`` values into public descriptors and
rejected ``max_tokens`` and ``next_page_token`` because it matched substrings.
Placeholders (``{token}``, ``{secret:vault_key}``) and vault handles
(``secret:airline_login``) are references, not secrets, and pass.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlsplit

_CREDENTIAL_NAMES = frozenset(
    """authorization proxy_authorization cookie set_cookie x_api_key api_key apikey
    x_auth_token access_token refresh_token id_token auth_token bearer bearer_token
    session_token session_id sessionid jsessionid phpsessid csrf_token xsrf_token
    x_csrf_token x_xsrf_token client_secret secret secret_key private_key password passwd
    pwd passcode pin cvv cvc card_number otp one_time_code totp vault_key master_key
    signing_key webhook_secret connection_string aws_secret_access_key""".split()
)

_PLACEHOLDER = re.compile(r"^\s*(?:(?:bearer|basic|token|apikey)\s+)?(?:\{[^{}]+\}|secret:[\w./-]+|vault:[\w./-]+|h6:[\w./-]+)\s*$", re.I)
_REDACTED = {"", "[redacted]", "***", "<redacted>", "redacted"}

_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("JSON web token", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    # A digit is required so prose such as "Bearer authentication" passes.
    ("bearer token", re.compile(r"\bbearer\s+(?=[A-Za-z0-9._~+/-]{0,200}\d)[A-Za-z0-9._~+/-]{16,}=*", re.I)),
    ("basic credential", re.compile(r"\bbasic\s+(?=[A-Za-z+/]{0,200}[0-9=])[A-Za-z0-9+/]{16,}={0,2}(?![A-Za-z])", re.I)),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    # Upper case and a digit are required so long URL slugs pass.
    ("API secret key", re.compile(r"\b(?:sk|rk)[-_](?=[A-Za-z0-9_-]{0,200}[A-Z])(?=[A-Za-z0-9_-]{0,200}\d)[A-Za-z0-9_-]{20,}")),
    ("Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("secret canary", re.compile(r"HYDRA_(?:CONTRACT_)?CANARY_SECRET|SHOULD_NOT_LEAK|SUPER_SECRET", re.I)),
)

# A full stop may end the sentence a card is typed in; a full stop before a digit is a decimal or a version.
_CARD_CANDIDATE = re.compile(r"(?<![\w.-])(?:\d[ -]?){13,18}\d(?![\w-]|\.\w)")
# Issuer ranges with their lengths, so EAN barcodes and order numbers that pass
# the Luhn check by chance are not refused.
_CARD_NUMBER = re.compile(
    r"^(?:4\d{15}(?:\d{3})?|(?:5[1-5]\d{14})|(?:2(?:22[1-9]|2[3-9]\d|[3-6]\d\d|7[01]\d|720)\d{12})|"
    r"3[47]\d{13}|3(?:0[0-5]|[68]\d)\d{11}|35\d{14}|(?:6011|65\d\d)\d{12}|60\d{14}|8[12]\d{14}|62\d{14,17})$"
)
_URL = re.compile(r"(?:https?|wss?|ftp)://[^\s\"'<>]+", re.I)
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<![\w.-])\+\d[\d ()-]{7,16}\d(?![\w-])")


@dataclass(frozen=True)
class SecretFinding:
    """Where a secret was seen and why, never the secret itself."""

    path: str
    reason: str


class SecretValueError(ValueError):
    """A record holding a credential or personal value was refused."""

    def __init__(self, findings: tuple[SecretFinding, ...]) -> None:
        self.findings = findings
        where = "; ".join(f"{f.reason} at {f.path}" for f in findings[:5])
        super().__init__(f"secret-looking or personal value refused: {where}")


def _normalise_name(name: str) -> str:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return re.sub(r"[^a-z0-9]+", "_", spaced.lower()).strip("_")


def is_credential_name(name: str) -> bool:
    """True when a key, header or parameter name holds a credential."""

    return _normalise_name(name) in _CREDENTIAL_NAMES


def _is_reference(value: str) -> bool:
    return value.strip().lower() in _REDACTED or bool(_PLACEHOLDER.match(value))


def _holds_literal(value: Any) -> bool:
    """True for an actual value (not absent, empty, boolean or a reference)."""

    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, str):
        return not _is_reference(value)
    return not (isinstance(value, (list, tuple, Mapping)) and not value)


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        n = int(char)
        if index % 2:
            n = n * 2 - 9 if n > 4 else n * 2
        total += n
    return total % 10 == 0


def _string_findings(value: str, path: str) -> list[SecretFinding]:
    if _is_reference(value):
        return []
    found = [SecretFinding(path, label) for label, rx in _VALUE_PATTERNS if rx.search(value)]
    for match in _CARD_CANDIDATE.finditer(value):
        digits = re.sub(r"\D", "", match.group())
        if _CARD_NUMBER.match(digits) and _luhn(digits):
            found.append(SecretFinding(path, "payment card number"))
    for match in _URL.finditer(value):
        try:
            parts = urlsplit(match.group())
            password = parts.password
            query = parse_qsl(parts.query, keep_blank_values=True)
        except ValueError:
            continue
        if password and not _is_reference(password):
            found.append(SecretFinding(path, "password in URL"))
        for key, item in query:
            if is_credential_name(key) and not _is_reference(item):
                found.append(SecretFinding(f"{path}?{key}", "credential in URL query"))
    return found


def find_secrets(value: Any, *, path: str = "$") -> tuple[SecretFinding, ...]:
    """Scan JSON-like data for credentials, by key name and by value shape.

    A JSON Schema that *declares* a ``password`` property is fine; a default,
    example or constant value for it is not.
    """

    found: list[SecretFinding] = []

    def visit(item: Any, where: str) -> None:
        if isinstance(item, str):
            found.extend(_string_findings(item, where))
        elif isinstance(item, Mapping):
            props = item.get("properties")
            if isinstance(props, Mapping):
                for name, sub in props.items():
                    if is_credential_name(str(name)) and isinstance(sub, Mapping):
                        for key in ("default", "const", "examples", "example", "enum"):
                            held = sub.get(key)
                            if held not in (None, "", (), []) and not (isinstance(held, str) and _is_reference(held)):
                                found.append(SecretFinding(f"{where}.properties.{name}.{key}", "credential in schema"))
            name = item.get("name")
            if isinstance(name, str) and is_credential_name(name):  # a Param or named argument
                ty = item.get("ty")
                held_values = [item.get("value"), item.get("example")]
                if isinstance(ty, Mapping):
                    held_values += [ty.get(k) for k in ("default", "const", "examples", "example", "enum")]
                if any(_holds_literal(v) for v in held_values):
                    found.append(SecretFinding(where, f"value for credential {name!r}"))
            for key, child in item.items():
                child_path = f"{where}.{key}"
                if key == "fingerprint" and "role" in item and isinstance(child, str) and child.isdigit():
                    continue  # an element's 64-bit hash, written as text: by chance 1 in 200 passes as a card
                if is_credential_name(str(key)) and isinstance(child, (str, int, float)) and _holds_literal(child):
                    found.append(SecretFinding(child_path, f"value under credential name {key!r}"))
                    continue
                found.extend(_string_findings(str(key), f"{where}.<key>"))
                visit(child, child_path)
        elif isinstance(item, (list, tuple)):
            for index, child in enumerate(item):
                visit(child, f"{where}[{index}]")

    visit(value, path)
    return tuple(found)


def find_personal_values(value: Any, *, path: str = "$") -> tuple[SecretFinding, ...]:
    """Flag e-mail addresses and international phone numbers (for shared bundles).

    ponytail: names and street addresses cannot be detected by pattern; bundles
    also carry no evidence or captured bodies, which is where those live.
    """

    found: list[SecretFinding] = []

    def visit(item: Any, where: str) -> None:
        if isinstance(item, str):
            if _EMAIL.search(item):
                found.append(SecretFinding(where, "e-mail address"))
            if _PHONE.search(item):
                found.append(SecretFinding(where, "phone number"))
        elif isinstance(item, Mapping):
            for key, child in item.items():
                visit(child, f"{where}.{key}")
        elif isinstance(item, (list, tuple)):
            for index, child in enumerate(item):
                visit(child, f"{where}[{index}]")

    visit(value, path)
    return tuple(found)


def refuse_secrets(value: Any, *, path: str = "$") -> None:
    """Raise :class:`SecretValueError` if ``value`` holds a secret."""

    findings = find_secrets(value, path=path)
    if findings:
        raise SecretValueError(findings)


REDACTED = "[REDACTED]"


def redact_text(value: str) -> str:
    """Replace secret-looking parts of one string, keeping the rest."""

    if _is_reference(value):
        return value
    for _, pattern in _VALUE_PATTERNS:
        value = pattern.sub(REDACTED, value)

    def card(match: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", match.group())
        return REDACTED if _CARD_NUMBER.match(digits) and _luhn(digits) else match.group()

    value = _CARD_CANDIDATE.sub(card, value)

    def url(match: re.Match[str]) -> str:
        text = match.group()
        text = re.sub(r"(://[^/@:\s]+:)[^@/\s]+(@)", rf"\g<1>{REDACTED}\2", text)

        def query(part: re.Match[str]) -> str:
            name, item = part.group(2), part.group(3)
            hide = is_credential_name(name) and not _is_reference(item)
            return f"{part.group(1)}{name}={REDACTED if hide else item}"

        return re.sub(r"([?&])([^=&#]+)=([^&#]*)", query, text)

    return _URL.sub(url, value)


def redact(value: Any) -> Any:
    """A copy of JSON-like data with secrets replaced (evidence is redacted at creation)."""

    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {
            key: REDACTED if is_credential_name(str(key)) and isinstance(child, (str, int, float))
            and not isinstance(child, bool) and not (isinstance(child, str) and _is_reference(child))
            else redact(child)
            for key, child in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(child) for child in value]
    return value
