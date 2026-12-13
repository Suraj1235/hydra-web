from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Iterable, Optional

from .credentials import (
    bootstrap_provider_secrets,
    has_provider_secret,
    provider_secret_name,
)
from .models import ChallengeDescriptor, SolutionLease
from .payloads import UnsupportedChallenge
from .providers import default_providers


logger = logging.getLogger("hydra_aci.challenges")


class ChallengeSolver:
    """Bounded provider failover using only H6-held credentials."""

    def __init__(
        self,
        providers: Optional[Iterable[Any]] = None,
        *,
        clock: Any = time.monotonic,
    ) -> None:
        self._providers = {provider.name: provider for provider in (providers or default_providers())}
        self._clock = clock
        self._failures = {name: 0 for name in self._providers}
        self._open_until = {name: 0.0 for name in self._providers}

    def __repr__(self) -> str:
        return f"ChallengeSolver(providers={list(self._providers)!r})"

    def health(self) -> dict[str, dict[str, Any]]:
        """Return redaction-safe in-process provider circuit state."""
        now = float(self._clock())
        return {
            name: {
                "failures": self._failures[name],
                "circuit": "open" if self._open_until[name] > now else "closed",
                "retry_after_ms": max(
                    0,
                    int((self._open_until[name] - now) * 1000),
                ),
            }
            for name in self._providers
        }

    def _record_success(self, name: str) -> None:
        self._failures[name] = 0
        self._open_until[name] = 0.0

    def _record_failure(self, name: str, config: Any) -> None:
        failures = self._failures[name] + 1
        self._failures[name] = failures
        threshold = max(1, int(getattr(config, "captcha_failure_threshold", 2)))
        if failures < threshold:
            return
        base = max(0.1, float(getattr(config, "captcha_cooldown_seconds", 30.0)))
        exponent = min(4, failures - threshold)
        self._open_until[name] = float(self._clock()) + min(300.0, base * (2**exponent))

    async def solve(
        self,
        descriptor: ChallengeDescriptor,
        config: Any,
        *,
        vault: Any,
        proxy: Optional[dict[str, Any]] = None,
    ) -> Optional[SolutionLease]:
        if vault is None:
            return None
        bootstrap_provider_secrets(vault, config)
        order = list(self._providers)
        preference = getattr(config, "captcha_provider", None)
        if preference in order:
            order.remove(preference)
            order.insert(0, preference)
        provider_timeout = max(0.01, float(getattr(config, "captcha_provider_timeout", 150.0)))
        total_timeout = max(provider_timeout, float(getattr(config, "captcha_total_timeout", 300.0)))

        try:
            async with asyncio.timeout(total_timeout):
                for name in order:
                    if not has_provider_secret(vault, name):
                        continue
                    if self._open_until[name] > float(self._clock()):
                        logger.warning(
                            "Challenge provider %s circuit is open; trying the next provider.",
                            name,
                        )
                        continue
                    provider = self._providers[name]
                    key_name = provider_secret_name(name)

                    async def invoke(api_key: str, _provider=provider):
                        return await _provider.solve(descriptor, api_key, proxy=proxy)

                    try:
                        async with asyncio.timeout(provider_timeout):
                            result = await vault.use_secret_async(
                                key_name,
                                invoke,
                                tool=f"captcha:{name}",
                            )
                    except asyncio.CancelledError:
                        raise
                    except UnsupportedChallenge:
                        logger.warning("Challenge provider %s was unavailable for this task.", name)
                        continue
                    except TimeoutError:
                        self._record_failure(name, config)
                        logger.warning("Challenge provider %s timed out; trying the next provider.", name)
                        continue
                    except Exception:
                        self._record_failure(name, config)
                        logger.warning("Challenge provider %s failed; trying the next provider.", name)
                        continue
                    if result is not None:
                        self._record_success(name)
                        return result
                    self._record_failure(name, config)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            logger.warning("Challenge solver exhausted its total time budget.")
        return None
