from __future__ import annotations

import json
from typing import Any, Mapping
from urllib.parse import quote, unquote, urlsplit

from .models import ChallengeDescriptor, ChallengeKind


class UnsupportedChallenge(ValueError):
    pass


_COMMON_TASK_TYPES: dict[ChallengeKind, str] = {
    ChallengeKind.RECAPTCHA_V2: "RecaptchaV2TaskProxyless",
    ChallengeKind.RECAPTCHA_V3: "RecaptchaV3TaskProxyless",
    ChallengeKind.RECAPTCHA_ENTERPRISE_V2: "RecaptchaV2EnterpriseTaskProxyless",
    ChallengeKind.RECAPTCHA_ENTERPRISE_V3: "RecaptchaV3EnterpriseTaskProxyless",
    ChallengeKind.HCAPTCHA: "HCaptchaTaskProxyless",
    ChallengeKind.TURNSTILE: "TurnstileTaskProxyless",
    ChallengeKind.ARKOSE: "FunCaptchaTaskProxyless",
    ChallengeKind.GEETEST_V3: "GeeTestTaskProxyless",
    ChallengeKind.GEETEST_V4: "GeeTestV4TaskProxyless",
    ChallengeKind.AWS_WAF: "AmazonTaskProxyless",
    ChallengeKind.DATADOME: "DataDomeSliderTask",
    ChallengeKind.IMAGE_TO_TEXT: "ImageToTextTask",
}

_CAPSOLVER_TYPES: dict[ChallengeKind, str] = {
    **_COMMON_TASK_TYPES,
    ChallengeKind.RECAPTCHA_V2: "ReCaptchaV2TaskProxyLess",
    ChallengeKind.RECAPTCHA_V3: "ReCaptchaV3TaskProxyLess",
    ChallengeKind.RECAPTCHA_ENTERPRISE_V2: "ReCaptchaV2EnterpriseTaskProxyLess",
    ChallengeKind.RECAPTCHA_ENTERPRISE_V3: "ReCaptchaV3EnterpriseTaskProxyLess",
    ChallengeKind.HCAPTCHA: "HCaptchaTaskProxyLess",
    ChallengeKind.TURNSTILE: "AntiTurnstileTaskProxyLess",
    ChallengeKind.ARKOSE: "FunCaptchaTaskProxyLess",
    ChallengeKind.GEETEST_V3: "GeeTestTaskProxyLess",
    ChallengeKind.GEETEST_V4: "GeeTestV4TaskProxyLess",
    ChallengeKind.AWS_WAF: "AntiAwsWafTaskProxyLess",
    ChallengeKind.DATADOME: "DatadomeSliderTask",
    ChallengeKind.CLOUDFLARE_MANAGED: "AntiCloudflareTask",
}


class ProviderTaskCompiler:
    """Compile a private descriptor into a provider task without credentials."""

    def compile(
        self,
        provider: str,
        descriptor: ChallengeDescriptor,
        *,
        proxy: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        provider_name = provider.lower().replace("-", "").replace("_", "")
        if provider_name == "2captcha":
            provider_name = "twocaptcha"
        task_types = _CAPSOLVER_TYPES if provider_name == "capsolver" else _COMMON_TASK_TYPES
        task_type = task_types.get(descriptor.kind)
        if task_type is None:
            raise UnsupportedChallenge(
                f"{provider} does not support challenge kind {descriptor.kind.value}."
            )
        if descriptor.proxy_required and not proxy:
            raise UnsupportedChallenge(
                f"{descriptor.kind.value} requires a session-matched proxy."
            )

        params = dict(descriptor.parameters)
        task: dict[str, Any] = {"type": task_type}
        if descriptor.kind is not ChallengeKind.IMAGE_TO_TEXT:
            task["websiteURL"] = descriptor.provider_url or descriptor.page_url

        token_kinds = {
            ChallengeKind.RECAPTCHA_V2,
            ChallengeKind.RECAPTCHA_V3,
            ChallengeKind.RECAPTCHA_ENTERPRISE_V2,
            ChallengeKind.RECAPTCHA_ENTERPRISE_V3,
            ChallengeKind.HCAPTCHA,
            ChallengeKind.TURNSTILE,
        }
        if descriptor.kind in token_kinds:
            self._required(task, "websiteKey", descriptor.site_key)

        if descriptor.kind in {ChallengeKind.RECAPTCHA_V3, ChallengeKind.RECAPTCHA_ENTERPRISE_V3}:
            task["pageAction"] = descriptor.action or params.get("pageAction") or "verify"
            task["minScore"] = float(params.get("minScore", 0.3))
        elif descriptor.kind in {ChallengeKind.RECAPTCHA_V2, ChallengeKind.RECAPTCHA_ENTERPRISE_V2}:
            task["isInvisible"] = bool(descriptor.invisible)
        elif descriptor.kind is ChallengeKind.HCAPTCHA:
            if params.get("rqdata"):
                task["enterprisePayload"] = {"rqdata": params["rqdata"]}
            task["isInvisible"] = bool(descriptor.invisible)
        elif descriptor.kind is ChallengeKind.TURNSTILE:
            self._compile_turnstile(task, provider_name, descriptor, params)
        elif descriptor.kind is ChallengeKind.ARKOSE:
            self._required(task, "websitePublicKey", descriptor.site_key)
            if params.get("blob"):
                task["data"] = json.dumps({"blob": str(params["blob"])}, separators=(",", ":"))
        elif descriptor.kind is ChallengeKind.GEETEST_V3:
            self._required(task, "gt", params.get("gt"))
            self._required(task, "challenge", params.get("challenge"))
        elif descriptor.kind is ChallengeKind.GEETEST_V4:
            self._required(task, "captchaId", params.get("captchaId"))
            if isinstance(params.get("initParameters"), dict):
                task["initParameters"] = dict(params["initParameters"])
        elif descriptor.kind is ChallengeKind.AWS_WAF:
            if descriptor.site_key:
                task["websiteKey"] = descriptor.site_key
            self._copy(task, params, "iv", "context", "challengeScript", "captchaScript", "jsapi")
        elif descriptor.kind is ChallengeKind.DATADOME:
            self._required(task, "captchaUrl", params.get("captchaUrl"))
            if provider_name == "capsolver":
                self._required(task, "userAgent", params.get("userAgent"))
            elif params.get("userAgent"):
                task["userAgent"] = params["userAgent"]
        elif descriptor.kind is ChallengeKind.CLOUDFLARE_MANAGED:
            if params.get("userAgent"):
                task["userAgent"] = params["userAgent"]
            if params.get("html"):
                task["html"] = params["html"]
        elif descriptor.kind is ChallengeKind.IMAGE_TO_TEXT:
            self._required(task, "body", params.get("body"))

        if proxy:
            if provider_name == "capsolver":
                if descriptor.kind is not ChallengeKind.TURNSTILE:
                    if task["type"].endswith("Proxyless"):
                        task["type"] = task["type"][: -len("Proxyless")]
                    elif task["type"].endswith("ProxyLess"):
                        task["type"] = task["type"][: -len("ProxyLess")]
                    task["proxy"] = self._capsolver_proxy(proxy)
            else:
                normalized_proxy = self._normalize_proxy(proxy)
                if task["type"].endswith("Proxyless"):
                    task["type"] = task["type"][: -len("Proxyless")]
                elif task["type"].endswith("ProxyLess"):
                    task["type"] = task["type"][: -len("ProxyLess")]
                task.update(normalized_proxy)
        return task

    @staticmethod
    def _compile_turnstile(
        task: dict[str, Any],
        provider: str,
        descriptor: ChallengeDescriptor,
        params: Mapping[str, Any],
    ) -> None:
        action = descriptor.action or params.get("action")
        cdata = params.get("cData") or params.get("cdata") or params.get("data")
        page_data = (
            params.get("chlPageData")
            or params.get("pageData")
            or params.get("pagedata")
        )

        if provider == "capsolver":
            task["type"] = "AntiTurnstileTaskProxyLess"
            metadata: dict[str, Any] = {}
            if action not in (None, ""):
                metadata["action"] = action
            if cdata not in (None, ""):
                metadata["cdata"] = cdata
            if metadata:
                task["metadata"] = metadata
            return

        if provider == "capmonster":
            task["type"] = "TurnstileTask"
            if action not in (None, ""):
                task["pageAction"] = action
            if cdata not in (None, ""):
                task["data"] = cdata
            if page_data not in (None, ""):
                task["pageData"] = page_data
            return

        if provider == "twocaptcha":
            task["type"] = "TurnstileTaskProxyless"
            if action not in (None, ""):
                task["action"] = action
            if cdata not in (None, ""):
                task["data"] = cdata
            if page_data not in (None, ""):
                task["pagedata"] = page_data
            return

        if action not in (None, ""):
            task["action"] = action
        if cdata not in (None, ""):
            task["cData"] = cdata
        if page_data not in (None, ""):
            task["chlPageData"] = page_data

    @staticmethod
    def _normalize_proxy(proxy: Mapping[str, Any]) -> dict[str, Any]:
        if "server" not in proxy:
            return {str(key): value for key, value in proxy.items()}
        parsed = urlsplit(str(proxy["server"]))
        if not parsed.hostname or parsed.port is None:
            raise UnsupportedChallenge("Session proxy is missing a host or port.")
        normalized: dict[str, Any] = {
            "proxyType": (parsed.scheme or "http").lower(),
            "proxyAddress": parsed.hostname,
            "proxyPort": parsed.port,
        }
        username = proxy.get("username") or parsed.username
        password = proxy.get("password") or parsed.password
        if username:
            normalized["proxyLogin"] = unquote(str(username))
        if password:
            normalized["proxyPassword"] = unquote(str(password))
        return normalized

    @staticmethod
    def _capsolver_proxy(proxy: Mapping[str, Any]) -> str:
        server = str(proxy.get("server") or "")
        parsed = urlsplit(server)
        if not parsed.hostname or parsed.port is None:
            raise UnsupportedChallenge("Session proxy is missing a host or port.")
        scheme = (parsed.scheme or "http").lower()
        username = proxy.get("username") or parsed.username
        password = proxy.get("password") or parsed.password
        credentials = ""
        if username:
            credentials = quote(unquote(str(username)), safe="")
            if password:
                credentials += f":{quote(unquote(str(password)), safe='')}"
            credentials += "@"
        return f"{scheme}://{credentials}{parsed.hostname}:{parsed.port}"

    @staticmethod
    def _required(target: dict[str, Any], name: str, value: Any) -> None:
        if value in (None, ""):
            raise UnsupportedChallenge(f"Challenge is missing required field {name}.")
        target[name] = value

    @staticmethod
    def _copy(target: dict[str, Any], source: Mapping[str, Any], *names: str) -> None:
        for name in names:
            if source.get(name) not in (None, ""):
                target[name] = source[name]
