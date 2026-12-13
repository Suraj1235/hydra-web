"""Open-source, keyless reCAPTCHA-v2 solver (Task 4A, §2A.8).

Passes reCAPTCHA v2 the way a person does: open the audio challenge, download
the audio clip, transcribe it locally with an open-source speech model
(faster-whisper), type the answer, and verify. No third-party solving service,
no API key. Human-paced and single-attempt (never hammered). If it cannot
solve — audio unavailable, transcription empty, rate-limited by the vendor —
it returns a typed non-success outcome so Head 7 can escalate rather than
fabricate a token.

Heavy deps (faster-whisper) are imported lazily inside the transcription call
so the structured path imports nothing extra.
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from enum import StrEnum
from typing import Any, Optional

logger = logging.getLogger("hydra_aci.challenges.local")

# Model kept small for CPU latency; cached across calls in-process.
_WHISPER_MODEL: Any = None
_RECAPTCHA_V2_KINDS = {"recaptcha_v2", "recaptcha_enterprise_v2"}
_HCAPTCHA_KINDS = {"hcaptcha"}


class LocalChallengeOutcome(StrEnum):
    """Verified result of one bounded local challenge attempt."""

    SOLVED = "solved"
    ATTEMPTED_NOT_VERIFIED = "attempted_not_verified"
    HUMAN_REQUIRED = "human_required"
    UNSUPPORTED = "unsupported"

    def __bool__(self) -> bool:
        """Preserve Head 7's legacy truth test without flattening outcomes."""
        return self is self.SOLVED


class LocalChallengeSolver:
    """Drive supported challenges through H5 and return a typed outcome."""

    async def solve_on_page(
        self, page: Any, descriptor: Any, camouflage: Optional[Any] = None
    ) -> LocalChallengeOutcome:
        kind = getattr(getattr(descriptor, "kind", None), "value", "")
        if kind not in _RECAPTCHA_V2_KINDS | _HCAPTCHA_KINDS:
            return LocalChallengeOutcome.UNSUPPORTED
        if camouflage is None:
            return LocalChallengeOutcome.HUMAN_REQUIRED
        try:
            if kind in _RECAPTCHA_V2_KINDS:
                return await self._recaptcha_v2_audio(page, camouflage)
            if kind in _HCAPTCHA_KINDS:
                return await self._hcaptcha_challenger(page, camouflage)
            return LocalChallengeOutcome.UNSUPPORTED
        except Exception as exc:  # noqa: BLE001 - any failure is an honest decline
            logger.info("local challenge solver declined (%s: %s)", type(exc).__name__, exc)
            return LocalChallengeOutcome.HUMAN_REQUIRED

    # ------------------------------------------------------------------
    # hCaptcha (open-source ONNX/YOLO image classifier via hcaptcha-challenger)
    # ------------------------------------------------------------------
    async def _hcaptcha_challenger(
        self, page: Any, camouflage: Any
    ) -> LocalChallengeOutcome:
        """Solve hCaptcha with the keyless OSS ``hcaptcha-challenger`` (ONNX/YOLO
        image models), the way a person clicks the matching tiles. No API key,
        no third-party solving service.

        Best-effort and HONEST: the package + its ONNX models are lazily imported;
        if they are unavailable, the installed API differs from what we drive, or
        the solve does not yield a verified token, this returns a typed non-success
        outcome so Head 7 can escalate rather than fabricate a token. Modern hCaptcha
        actively resists ONNX solvers, so a clean decline is common and correct.
        The concrete drive is defensive (multiple known entry points across
        hcaptcha-challenger versions) and fully wrapped -- any mismatch degrades
        to a decline, never a crash and never a fake token."""
        try:
            import hcaptcha_challenger as hc  # lazy: heavy dep (ONNX + models)
        except Exception:
            logger.info(
                "hcaptcha-challenger unavailable; cannot solve hCaptcha "
                "(honest decline -- install hcaptcha-challenger + ONNX models to enable)"
            )
            return LocalChallengeOutcome.HUMAN_REQUIRED
        try:
            govern = getattr(camouflage, "govern_page_actions", None)
            if not callable(govern):
                return LocalChallengeOutcome.HUMAN_REQUIRED
            governed_page = govern(page)
            solved = False
            # hcaptcha-challenger's public surface has shifted across releases;
            # probe the known page-driving entry points defensively so a version
            # skew degrades to a decline instead of an AttributeError.
            agent_factory = (
                getattr(hc, "AgentV", None)
                or getattr(getattr(hc, "agent", None), "AgentV", None)
                or getattr(hc, "AgentT", None)
                or getattr(getattr(hc, "agents", None), "AgentT", None)
            )
            if agent_factory is None:
                logger.info("hcaptcha-challenger present but no known Agent entry point; declining")
                return LocalChallengeOutcome.HUMAN_REQUIRED
            agent = None
            for ctor in ("from_page", "into_solver"):
                factory = getattr(agent_factory, ctor, None)
                if callable(factory):
                    try:
                        agent = factory(page=governed_page)
                    except TypeError:
                        agent = factory(governed_page)
                    break
            if agent is None and callable(agent_factory):
                agent = agent_factory(governed_page)
            if agent is None:
                return LocalChallengeOutcome.HUMAN_REQUIRED
            for drive in ("execute", "solve", "__call__", "run"):
                fn = getattr(agent, drive, None)
                if callable(fn):
                    res = fn()
                    if asyncio.iscoroutine(res):
                        await res
                    solved = True
                    break
            if not solved:
                return LocalChallengeOutcome.HUMAN_REQUIRED
            await asyncio.sleep(1.5)
            if await self._hcaptcha_has_token(page):
                return LocalChallengeOutcome.SOLVED
            return LocalChallengeOutcome.ATTEMPTED_NOT_VERIFIED
        except Exception as exc:  # noqa: BLE001 - any failure is an honest decline
            logger.info("hcaptcha-challenger declined (%s: %s)", type(exc).__name__, exc)
            return LocalChallengeOutcome.HUMAN_REQUIRED

    @staticmethod
    async def _hcaptcha_has_token(page: Any) -> bool:
        """A solved hCaptcha writes a token into the ``h-captcha-response`` (and
        ``g-recaptcha-response`` compat) textarea(s)."""
        try:
            token = await page.evaluate(
                "() => { try {"
                " const names = ['h-captcha-response','g-recaptcha-response'];"
                " for (const n of names) {"
                "   const el = document.querySelector('textarea[name=\"'+n+'\"]');"
                "   if (el && el.value) return el.value;"
                " } return ''; } catch (e) { return ''; } }"
            )
        except Exception:
            return False
        return bool(token and len(str(token)) > 20)

    # ------------------------------------------------------------------
    # reCAPTCHA v2 (audio)
    # ------------------------------------------------------------------
    async def _recaptcha_v2_audio(
        self, page: Any, cam: Any
    ) -> LocalChallengeOutcome:
        # Checkbox v2 starts in the anchor iframe. Invisible v2 has no usable
        # checkbox: submit opens the puzzle bframe directly, so trying to wait
        # for ``#recaptcha-anchor`` can only time out. Detect that already-open
        # puzzle read-only, then enter the same H5-governed audio flow.
        bframe_selector = 'iframe[src*="recaptcha"][src*="bframe"]'
        challenge_open = False
        page_locator = getattr(page, "locator", None)
        if callable(page_locator):
            try:
                challenge_open = bool(
                    await page_locator(bframe_selector).is_visible()
                )
            except Exception:
                challenge_open = False

        if not challenge_open:
            anchor = page.frame_locator(
                'iframe[src*="recaptcha"][src*="anchor"], '
                'iframe[title="reCAPTCHA"]'
            )
            checkbox = anchor.locator("#recaptcha-anchor")
            await checkbox.wait_for(state="visible", timeout=8000)
            await asyncio.sleep(0.7)
            await cam.human_click_locator(
                page, checkbox, target_name="reCAPTCHA checkbox"
            )
            await asyncio.sleep(2.0)
            if await self._has_token(page):  # passive pass (good fingerprint)
                return LocalChallengeOutcome.SOLVED

        bframe = page.frame_locator(bframe_selector)
        audio_button = bframe.locator("#recaptcha-audio-button")
        try:
            await audio_button.wait_for(state="visible", timeout=8000)
        except Exception as exc:
            logger.info(
                "reCAPTCHA audio route unavailable: audio control not visible (%s)",
                type(exc).__name__,
            )
            return LocalChallengeOutcome.HUMAN_REQUIRED
        await asyncio.sleep(0.5)
        await cam.human_click_locator(
            page, audio_button, target_name="reCAPTCHA audio challenge"
        )
        await asyncio.sleep(1.5)

        # Vendor may block automated audio ("Try again later") -> honest decline.
        download = bframe.locator(".rc-audiochallenge-tdownload-link")
        try:
            await download.wait_for(state="visible", timeout=6000)
        except Exception as exc:
            logger.info(
                "reCAPTCHA audio route unavailable: download link not visible (%s)",
                type(exc).__name__,
            )
            return LocalChallengeOutcome.HUMAN_REQUIRED
        audio_url = await download.get_attribute("href")
        if not audio_url:
            logger.info("reCAPTCHA audio route unavailable: download URL missing")
            return LocalChallengeOutcome.HUMAN_REQUIRED

        mp3_path = await self._download_audio(page, audio_url)
        if not mp3_path:
            logger.info("reCAPTCHA audio route unavailable: audio download failed")
            return LocalChallengeOutcome.HUMAN_REQUIRED
        transcript = await asyncio.to_thread(self._transcribe, mp3_path)
        try:
            os.remove(mp3_path)
        except OSError:
            pass
        if not transcript or not transcript.strip():
            logger.info("reCAPTCHA audio route unavailable: local transcription was empty")
            return LocalChallengeOutcome.HUMAN_REQUIRED

        await cam.human_fill_locator(
            bframe, transcript.strip(), selector="#audio-response"
        )
        await asyncio.sleep(0.4)
        await cam.human_click_locator(
            page,
            bframe,
            selector="#recaptcha-verify-button",
            target_name="reCAPTCHA verify",
        )
        await asyncio.sleep(2.5)
        if await self._has_token(page):
            return LocalChallengeOutcome.SOLVED
        logger.info("reCAPTCHA audio answer was submitted but no token was verified")
        return LocalChallengeOutcome.ATTEMPTED_NOT_VERIFIED

    @staticmethod
    async def _download_audio(page: Any, url: str) -> Optional[str]:
        # Fetch through the browser context so the vendor sees the same
        # session/cookies as the challenge (a raw urllib GET is often rejected).
        try:
            resp = await page.request.get(url)
            body = await resp.body()
        except Exception:
            return None
        if not body:
            return None
        path = os.path.join(tempfile.mkdtemp(prefix="rc_audio_"), "challenge.mp3")
        with open(path, "wb") as fh:
            fh.write(body)
        return path

    @staticmethod
    def _transcribe(mp3_path: str) -> str:
        global _WHISPER_MODEL
        try:
            from faster_whisper import WhisperModel  # lazy: heavy dep
        except Exception:
            logger.info("faster-whisper unavailable; cannot solve reCAPTCHA audio")
            return ""
        if _WHISPER_MODEL is None:
            _WHISPER_MODEL = WhisperModel("base", device="cpu", compute_type="int8")
        segments, _ = _WHISPER_MODEL.transcribe(mp3_path, language="en")
        return " ".join(seg.text for seg in segments)

    @staticmethod
    async def _has_token(page: Any) -> bool:
        try:
            token = await page.evaluate(
                "() => { try {"
                " const g = (window.grecaptcha && grecaptcha.getResponse && grecaptcha.getResponse()) || '';"
                " if (g) return g;"
                " const el = document.querySelector('textarea[name=\"g-recaptcha-response\"]');"
                " return el ? el.value : '';"
                "} catch (e) { return ''; } }"
            )
        except Exception:
            return False
        return bool(token and len(str(token)) > 20)
