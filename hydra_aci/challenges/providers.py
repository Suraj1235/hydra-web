from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import unquote, urlsplit

import httpx

from .models import ChallengeDescriptor, ChallengeKind, SolutionLease
from .payloads import ProviderTaskCompiler


class ProviderFailure(RuntimeError):
    """Sanitized provider error. Response bodies and credentials are omitted."""


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    create_url: str
    result_url: str
    request_timeout: float = 30.0
    poll_interval: float = 3.0
    max_polls: int = 40


class JsonTaskProvider:
    """Adapter for createTask/getTaskResult JSON providers."""

    def __init__(
        self,
        spec: ProviderSpec,
        *,
        compiler: Optional[ProviderTaskCompiler] = None,
        client_factory: Callable[..., Any] = httpx.AsyncClient,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.spec = spec
        self.name = spec.name
        self.compiler = compiler or ProviderTaskCompiler()
        self._client_factory = client_factory
        self._sleep = sleep

    def __repr__(self) -> str:
        return f"JsonTaskProvider(name={self.name!r})"

    async def solve(
        self,
        descriptor: ChallengeDescriptor,
        api_key: str,
        *,
        proxy: Optional[dict[str, Any]] = None,
    ) -> Optional[SolutionLease]:
        task = self.compiler.compile(self.name, descriptor, proxy=proxy)
        async with self._client_factory(timeout=self.spec.request_timeout) as client:
            create = await client.post(
                self.spec.create_url,
                json={"clientKey": api_key, "task": task},
            )
            self._raise_http(create)
            created = self._json(create)
            self._raise_provider(created, "create")
            task_id = created.get("taskId")
            if task_id in (None, ""):
                raise ProviderFailure(f"{self.name}:create:missing_task_id")

            for _ in range(self.spec.max_polls):
                await self._sleep(self.spec.poll_interval)
                response = await client.post(
                    self.spec.result_url,
                    json={"clientKey": api_key, "taskId": task_id},
                )
                self._raise_http(response)
                result = self._json(response)
                self._raise_provider(result, "poll")
                status = str(result.get("status") or "").lower()
                if status in {"processing", "queued", "idle"}:
                    continue
                if status == "ready":
                    values, user_agent = self._solution_values(result.get("solution"))
                    if not values:
                        raise ProviderFailure(f"{self.name}:poll:empty_solution")
                    return SolutionLease(
                        provider=self.name,
                        task_id=str(task_id),
                        values=values,
                        user_agent=user_agent,
                    )
                if status in {"failed", "error"}:
                    raise ProviderFailure(f"{self.name}:poll:failed")
            raise ProviderFailure(f"{self.name}:poll:timeout")

    @staticmethod
    def _raise_http(response: Any) -> None:
        raise_for_status = getattr(response, "raise_for_status", None)
        if callable(raise_for_status):
            raise_for_status()

    @staticmethod
    def _json(response: Any) -> dict[str, Any]:
        payload = response.json()
        if not isinstance(payload, dict):
            raise ProviderFailure("provider:invalid_json_shape")
        return payload

    def _raise_provider(self, payload: dict[str, Any], stage: str) -> None:
        if int(payload.get("errorId") or 0) == 0:
            return
        code = str(payload.get("errorCode") or "provider_error")[:80]
        raise ProviderFailure(f"{self.name}:{stage}:{code}")

    @staticmethod
    def _solution_values(solution: Any) -> tuple[dict[str, str], Optional[str]]:
        if not isinstance(solution, dict):
            return {}, None
        aliases = {
            "gRecaptchaResponse": "token",
            "token": "token",
            "text": "text",
            "captcha_voucher": "token",
            "existing_token": "token",
            "awsWafToken": "aws_waf_token",
            "cookie": "cookie",
            "geetest_challenge": "geetest_challenge",
            "geetest_validate": "geetest_validate",
            "geetest_seccode": "geetest_seccode",
            "captcha_id": "captcha_id",
            "lot_number": "lot_number",
            "pass_token": "pass_token",
            "gen_time": "gen_time",
            "captcha_output": "captcha_output",
        }
        values: dict[str, str] = {}
        cookies = solution.get("cookies")
        if isinstance(cookies, dict):
            for name, value in cookies.items():
                if name and value not in (None, ""):
                    values[f"cookie:{name}"] = str(value)
        elif isinstance(cookies, list):
            for cookie in cookies:
                if not isinstance(cookie, dict):
                    continue
                name = cookie.get("name")
                value = cookie.get("value")
                if name and value not in (None, ""):
                    values[f"cookie:{name}"] = str(value)
        for source, target in aliases.items():
            value = solution.get(source)
            if value not in (None, "", [], {}):
                values[target] = str(value)
        user_agent = solution.get("userAgent") or solution.get("user_agent")
        return values, str(user_agent) if user_agent else None


class NopechaProvider:
    """Adapter for NopeCHA's enqueue/poll token protocol."""

    name = "nopecha"
    url = "https://api.nopecha.com/v1/token"
    _types = {
        ChallengeKind.RECAPTCHA_V2: "recaptcha2",
        ChallengeKind.RECAPTCHA_V3: "recaptcha3",
        ChallengeKind.RECAPTCHA_ENTERPRISE_V2: "recaptcha2",
        ChallengeKind.RECAPTCHA_ENTERPRISE_V3: "recaptcha3",
        ChallengeKind.HCAPTCHA: "hcaptcha",
        ChallengeKind.TURNSTILE: "turnstile",
    }

    def __init__(
        self,
        *,
        client_factory: Callable[..., Any] = httpx.AsyncClient,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        request_timeout: float = 30.0,
        poll_interval: float = 3.0,
        max_polls: int = 40,
    ) -> None:
        self._client_factory = client_factory
        self._sleep = sleep
        self.request_timeout = request_timeout
        self.poll_interval = poll_interval
        self.max_polls = max_polls

    def __repr__(self) -> str:
        return "NopechaProvider()"

    async def solve(
        self,
        descriptor: ChallengeDescriptor,
        api_key: str,
        *,
        proxy: Optional[dict[str, Any]] = None,
    ) -> Optional[SolutionLease]:
        task_type = self._types.get(descriptor.kind)
        if task_type is None:
            from .payloads import UnsupportedChallenge

            raise UnsupportedChallenge(
                f"NopeCHA does not support {descriptor.kind.value} in this adapter."
            )
        if descriptor.kind is ChallengeKind.TURNSTILE and not proxy:
            from .payloads import UnsupportedChallenge

            raise UnsupportedChallenge(
                "NopeCHA Turnstile solving requires the active browser proxy."
            )
        endpoint = f"{self.url}/{task_type}"
        headers = {"Authorization": f"Basic {api_key}"}
        payload: dict[str, Any] = {
            "url": descriptor.provider_url or descriptor.page_url,
        }
        if descriptor.site_key:
            payload["sitekey"] = descriptor.site_key
        data: dict[str, Any] = {}
        if descriptor.action:
            data["action"] = descriptor.action
        cdata = descriptor.parameters.get("cData") or descriptor.parameters.get("cdata")
        if cdata:
            data["cdata"] = cdata
        if data:
            payload["data"] = data
        if descriptor.enterprise:
            payload["enterprise"] = True
        if proxy:
            payload["proxy"] = self._normalize_proxy(proxy)
        async with self._client_factory(timeout=self.request_timeout) as client:
            created_response = await client.post(endpoint, json=payload, headers=headers)
            JsonTaskProvider._raise_http(created_response)
            created = JsonTaskProvider._json(created_response)
            task_id = created.get("data")
            if not task_id or isinstance(task_id, list):
                raise ProviderFailure("nopecha:create:missing_task_id")
            for _ in range(self.max_polls):
                await self._sleep(self.poll_interval)
                result_response = await client.get(
                    endpoint,
                    params={"id": task_id},
                    headers=headers,
                )
                JsonTaskProvider._raise_http(result_response)
                result = JsonTaskProvider._json(result_response)
                value = result.get("data")
                if value:
                    token = value[0] if isinstance(value, list) else value
                    return SolutionLease(
                        provider=self.name,
                        task_id=str(task_id),
                        values={"token": str(token)},
                    )
                error = result.get("error")
                if error is not None and str(error) != "14":
                    raise ProviderFailure("nopecha:poll:failed")
            raise ProviderFailure("nopecha:poll:timeout")

    @staticmethod
    def _normalize_proxy(proxy: dict[str, Any]) -> dict[str, Any]:
        if "server" not in proxy:
            return {str(key): value for key, value in proxy.items()}
        parsed = urlsplit(str(proxy["server"]))
        if not parsed.hostname or parsed.port is None:
            from .payloads import UnsupportedChallenge

            raise UnsupportedChallenge("Session proxy is missing a host or port.")
        normalized: dict[str, Any] = {
            "scheme": (parsed.scheme or "http").lower(),
            "host": parsed.hostname,
            "port": parsed.port,
        }
        username = proxy.get("username") or parsed.username
        password = proxy.get("password") or parsed.password
        if username:
            normalized["username"] = unquote(str(username))
        if password:
            normalized["password"] = unquote(str(password))
        return normalized


def default_providers() -> list[Any]:
    return [
        JsonTaskProvider(
            ProviderSpec(
                "capsolver",
                "https://api.capsolver.com/createTask",
                "https://api.capsolver.com/getTaskResult",
            )
        ),
        JsonTaskProvider(
            ProviderSpec(
                "capmonster",
                "https://api.capmonster.cloud/createTask",
                "https://api.capmonster.cloud/getTaskResult",
            )
        ),
        JsonTaskProvider(
            ProviderSpec(
                "anticaptcha",
                "https://api.anti-captcha.com/createTask",
                "https://api.anti-captcha.com/getTaskResult",
            )
        ),
        JsonTaskProvider(
            ProviderSpec(
                "twocaptcha",
                "https://api.2captcha.com/createTask",
                "https://api.2captcha.com/getTaskResult",
            )
        ),
        NopechaProvider(),
    ]
