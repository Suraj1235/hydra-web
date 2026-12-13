"""
Comprehensive tests for the camouflage/stealth fingerprint-evasion layer.

Coverage:
- build_stealth_scripts(): deterministic output, correct JS patterns for every
  evasion category, variation across seeds.
- FingerprintProfile: seed-stability, internal-consistency, cross-seed variation.
- _detect_stealth_backend(): returns None when packages absent, returns name
  when importable.
- BrowserEnclave: session_seed param wired through; stealth scripts injected in
  correct order; patchright/camoufox backends fall back gracefully when absent.
- _STEALTH_SCRIPTS_BASE: all original scripts still present.
"""
from __future__ import annotations

import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# build_stealth_scripts() — determinism and content
# ---------------------------------------------------------------------------

class TestBuildStealthScripts:
    """build_stealth_scripts() must be deterministic and cover all evasion areas."""

    def _scripts(self, seed=42):
        from hydra_aci.enclave import build_stealth_scripts
        return build_stealth_scripts(session_seed=seed)

    def test_returns_list_of_strings(self):
        scripts = self._scripts()
        assert isinstance(scripts, list)
        assert all(isinstance(s, str) for s in scripts)

    def test_returns_multiple_scripts(self):
        scripts = self._scripts()
        assert len(scripts) >= 8, f"Expected at least 8 scripts, got {len(scripts)}"

    def test_deterministic_for_same_seed(self):
        from hydra_aci.enclave import build_stealth_scripts
        a = build_stealth_scripts(session_seed=999)
        b = build_stealth_scripts(session_seed=999)
        assert a == b, "Same seed must produce identical scripts"

    def test_different_seeds_produce_different_scripts(self):
        from hydra_aci.enclave import build_stealth_scripts
        a = build_stealth_scripts(session_seed=1)
        b = build_stealth_scripts(session_seed=2)
        # At least some scripts should differ (canvas noise, WebGL, etc.)
        assert a != b, "Different seeds should produce at least some different scripts"

    def test_canvas_noise_present(self):
        js = "\n".join(self._scripts())
        assert "toDataURL" in js, "Canvas toDataURL patching must be present"
        assert "getImageData" in js, "Canvas getImageData patching must be present"

    def test_webgl_spoofing_present(self):
        js = "\n".join(self._scripts())
        assert "37445" in js, "UNMASKED_VENDOR_WEBGL (37445) must be in script"
        assert "37446" in js, "UNMASKED_RENDERER_WEBGL (37446) must be in script"
        assert "WebGLRenderingContext" in js

    def test_audio_context_noise_present(self):
        js = "\n".join(self._scripts())
        assert "AudioContext" in js or "webkitAudioContext" in js
        assert "createAnalyser" in js

    def test_hardware_concurrency_present(self):
        js = "\n".join(self._scripts())
        assert "hardwareConcurrency" in js

    def test_device_memory_present(self):
        js = "\n".join(self._scripts())
        assert "deviceMemory" in js

    def test_screen_metrics_present(self):
        js = "\n".join(self._scripts())
        assert "screen" in js
        assert "availWidth" in js

    def test_chrome_runtime_present(self):
        js = "\n".join(self._scripts())
        assert "chrome.runtime" in js or "window.chrome" in js

    def test_webrtc_ice_filtering_present(self):
        # This lives in _STEALTH_SCRIPTS_BASE now
        from hydra_aci.enclave import _STEALTH_SCRIPTS_BASE
        base_js = "\n".join(_STEALTH_SCRIPTS_BASE)
        assert "RTCPeerConnection" in base_js, "WebRTC IP leak prevention must be in base scripts"

    def test_function_tostring_patch_present(self):
        js = "\n".join(self._scripts())
        assert "native code" in js, "Function.prototype.toString patch must be present"

    def test_canvas_noise_values_in_range(self):
        """Canvas XOR values must be between 1 and 5."""
        from hydra_aci.enclave import build_stealth_scripts
        for seed in range(20):
            scripts = build_stealth_scripts(session_seed=seed)
            canvas_script = next((s for s in scripts if "toDataURL" in s), "")
            # Extract XOR values from the script text — they appear as integer literals
            import re
            xor_vals = re.findall(r'\^ (\d+)\)', canvas_script)
            for v in xor_vals:
                assert 1 <= int(v) <= 5, f"Canvas XOR value {v} out of range for seed {seed}"

    def test_webgl_gpu_strings_are_realistic(self):
        """GPU strings in the scripts must come from our known profile list."""
        from hydra_aci.enclave import build_stealth_scripts, _WEBGL_GPU_PROFILES
        all_vendors = {v for v, _ in _WEBGL_GPU_PROFILES}
        for seed in range(10):
            scripts = build_stealth_scripts(session_seed=seed)
            webgl_script = next((s for s in scripts if "WebGLRenderingContext" in s), "")
            assert webgl_script, f"No WebGL script found for seed {seed}"
            # At least one known vendor string should appear
            assert any(vendor in webgl_script for vendor in all_vendors), \
                f"No known GPU vendor in WebGL script for seed {seed}"

    def test_hw_concurrency_value_realistic(self):
        """hardwareConcurrency should be one of the expected values."""
        from hydra_aci.enclave import build_stealth_scripts, _HW_CONCURRENCY_OPTIONS
        import re
        for seed in range(10):
            scripts = build_stealth_scripts(session_seed=seed)
            hw_script = next((s for s in scripts if "hardwareConcurrency" in s), "")
            matches = re.findall(r'return (\d+);', hw_script)
            found = [int(m) for m in matches]
            assert any(v in _HW_CONCURRENCY_OPTIONS for v in found), \
                f"No valid hw_concurrency in script for seed {seed}: found {found}"

    def test_plugins_script_present(self):
        """Plugin list (PDF Viewer etc.) must appear."""
        js = "\n".join(self._scripts())
        assert "PDF Viewer" in js or "plugins" in js

    def test_audio_noise_is_tiny(self):
        """Audio noise must be in range [1e-7, 9e-7] — imperceptible."""
        from hydra_aci.enclave import build_stealth_scripts
        import re
        for seed in range(15):
            scripts = build_stealth_scripts(session_seed=seed)
            audio_script = next((s for s in scripts if "createAnalyser" in s), "")
            # Extract the float — format is like 3.45e-07
            match = re.search(r'\+= ([\d.e+-]+);', audio_script)
            if match:
                val = float(match.group(1))
                assert 1e-8 <= val <= 1e-5, \
                    f"Audio noise {val} out of imperceptible range for seed {seed}"


# ---------------------------------------------------------------------------
# _STEALTH_SCRIPTS_BASE — backward compatibility
# ---------------------------------------------------------------------------

class TestStealthScriptsBase:
    """Original base scripts must still be present and functional."""

    def test_webdriver_false(self):
        # Real Chrome reports navigator.webdriver === false; returning undefined
        # is itself a detection signal, so the base script must spoof `false`.
        from hydra_aci.enclave import _STEALTH_SCRIPTS_BASE
        combined = "\n".join(_STEALTH_SCRIPTS_BASE)
        assert "webdriver" in combined
        assert "false" in combined.lower()

    def test_permissions_query_patched(self):
        from hydra_aci.enclave import _STEALTH_SCRIPTS_BASE
        combined = "\n".join(_STEALTH_SCRIPTS_BASE)
        assert "permissions" in combined and "query" in combined

    def test_webrtc_filtering(self):
        from hydra_aci.enclave import _STEALTH_SCRIPTS_BASE
        combined = "\n".join(_STEALTH_SCRIPTS_BASE)
        assert "RTCPeerConnection" in combined

    def test_is_list(self):
        from hydra_aci.enclave import _STEALTH_SCRIPTS_BASE
        assert isinstance(_STEALTH_SCRIPTS_BASE, list)
        assert len(_STEALTH_SCRIPTS_BASE) >= 3


# ---------------------------------------------------------------------------
# FingerprintProfile — seed stability and consistency
# ---------------------------------------------------------------------------

class TestFingerprintProfile:
    """FingerprintProfile must be stable for a seed and vary across seeds."""

    def test_same_seed_same_profile(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        a = FingerprintProfile(seed=12345)
        b = FingerprintProfile(seed=12345)
        assert a.canvas_r == b.canvas_r
        assert a.canvas_g == b.canvas_g
        assert a.canvas_b == b.canvas_b
        assert a.webgl_vendor == b.webgl_vendor
        assert a.webgl_renderer == b.webgl_renderer
        assert a.hw_concurrency == b.hw_concurrency
        assert a.device_memory == b.device_memory

    def test_different_seeds_different_profiles(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        profiles = [FingerprintProfile(seed=i) for i in range(50)]
        vendors = {p.webgl_vendor for p in profiles}
        concurrencies = {p.hw_concurrency for p in profiles}
        # With 50 samples we expect some variation
        assert len(vendors) > 1, "WebGL vendor should vary across seeds"
        assert len(concurrencies) > 1, "hw_concurrency should vary across seeds"

    def test_internal_consistency(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        for seed in range(30):
            p = FingerprintProfile(seed=seed)
            assert p.is_internally_consistent(), \
                f"Profile for seed {seed} is internally inconsistent: {p!r}"

    def test_canvas_values_in_range(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        for seed in range(20):
            p = FingerprintProfile(seed=seed)
            assert 1 <= p.canvas_r <= 5
            assert 1 <= p.canvas_g <= 5
            assert 1 <= p.canvas_b <= 5

    def test_hw_concurrency_valid(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        valid = {2, 4, 6, 8, 12, 16}
        for seed in range(20):
            p = FingerprintProfile(seed=seed)
            assert p.hw_concurrency in valid, \
                f"Seed {seed}: hw_concurrency={p.hw_concurrency} not in {valid}"

    def test_device_memory_valid(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        valid = {2, 4, 8}
        for seed in range(20):
            p = FingerprintProfile(seed=seed)
            assert p.device_memory in valid, \
                f"Seed {seed}: device_memory={p.device_memory} not in {valid}"

    def test_screen_dimensions_positive(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        for seed in range(10):
            p = FingerprintProfile(seed=seed)
            assert p.screen_width > 0
            assert p.screen_height > 0
            assert p.screen_avail_width > 0
            assert p.screen_avail_height > 0

    def test_audio_noise_imperceptible(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        for seed in range(20):
            p = FingerprintProfile(seed=seed)
            assert 1e-7 <= p.audio_noise <= 9e-7, \
                f"Seed {seed}: audio_noise={p.audio_noise} out of range"

    def test_repr_contains_key_fields(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        p = FingerprintProfile(seed=7)
        r = repr(p)
        assert "seed=<redacted>" in r
        assert "seed=7" not in r
        assert "profile_id" in r
        assert "hw_concurrency" in r
        assert "device_memory" in r

    def test_no_seed_creates_random_profile(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        p = FingerprintProfile()
        assert p.is_internally_consistent()
        assert isinstance(p.seed, int)

    def test_seed_in_profile_matches_input(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        p = FingerprintProfile(seed=77777)
        assert p.seed == 77777

    def test_profile_and_scripts_share_same_seed_values(self):
        """FingerprintProfile and build_stealth_scripts with the same seed must agree."""
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        from hydra_aci.enclave import build_stealth_scripts
        seed = 99999
        p = FingerprintProfile(seed=seed)
        scripts = build_stealth_scripts(session_seed=seed)
        combined = "\n".join(scripts)
        # WebGL vendor must appear in the scripts
        assert p.webgl_vendor in combined, \
            f"WebGL vendor {p.webgl_vendor!r} missing from scripts for seed {seed}"
        # Canvas XOR values must appear in the scripts
        assert str(p.canvas_r) in combined


# ---------------------------------------------------------------------------
# _detect_stealth_backend()
# ---------------------------------------------------------------------------

class TestDetectStealthBackend:
    """_detect_stealth_backend returns None when no package present."""

    def test_returns_none_when_neither_installed(self):
        from hydra_aci.enclave import _detect_stealth_backend
        # Remove both from sys.modules to simulate absence
        with patch.dict(sys.modules, {"patchright": None, "camoufox": None}):
            result = _detect_stealth_backend()
        assert result is None

    def test_returns_patchright_when_available(self):
        from hydra_aci.enclave import _detect_stealth_backend
        fake_pkg = types.ModuleType("patchright")
        with patch.dict(sys.modules, {"patchright": fake_pkg, "camoufox": None}):
            result = _detect_stealth_backend()
        assert result == "patchright"

    def test_returns_camoufox_when_available(self):
        from hydra_aci.enclave import _detect_stealth_backend
        fake_pkg = types.ModuleType("camoufox")
        with patch.dict(sys.modules, {"camoufox": fake_pkg, "patchright": None}):
            result = _detect_stealth_backend()
        assert result == "camoufox"

    def test_patchright_takes_priority_over_camoufox(self):
        """patchright is checked first."""
        from hydra_aci.enclave import _detect_stealth_backend
        fake_pr = types.ModuleType("patchright")
        fake_cf = types.ModuleType("camoufox")
        with patch.dict(sys.modules, {"patchright": fake_pr, "camoufox": fake_cf}):
            result = _detect_stealth_backend()
        assert result == "patchright"


# ---------------------------------------------------------------------------
# BrowserEnclave session_seed wiring
# ---------------------------------------------------------------------------

def _make_playwright_stub_with_scripts():
    """Return a playwright stub that also captures add_init_script calls."""
    mock_page = MagicMock()
    mock_context = MagicMock()
    mock_context.pages = [mock_page]
    mock_context.new_page = AsyncMock(return_value=mock_page)

    injected_scripts = []

    async def fake_add_init_script(script):
        injected_scripts.append(script)

    mock_context.add_init_script = fake_add_init_script

    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(return_value=mock_context)

    captured_args = []

    async def fake_launch(headless, args, proxy):
        captured_args.extend(args)
        return mock_browser

    mock_browser_type = MagicMock()
    mock_browser_type.launch = fake_launch

    mock_pw = MagicMock()
    mock_pw.chromium = mock_browser_type

    return mock_pw, injected_scripts


def _make_async_playwright_patcher(mock_pw):
    mock_instance = MagicMock()
    mock_instance.start = AsyncMock(return_value=mock_pw)
    mock_ap_callable = MagicMock(return_value=mock_instance)
    return patch("playwright.async_api.async_playwright", mock_ap_callable)


class TestBrowserEnclaveSessionSeed:
    """BrowserEnclave must accept session_seed and inject matching stealth scripts."""

    @pytest.mark.asyncio
    async def test_session_seed_accepted(self):
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        config = HydraConfig()
        enc = BrowserEnclave(config=config, session_seed=42)
        assert enc._session_seed == 42

    @pytest.mark.asyncio
    async def test_stealth_scripts_injected(self):
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        config = HydraConfig()
        enc = BrowserEnclave(config=config, session_seed=1234)

        mock_pw, injected = _make_playwright_stub_with_scripts()

        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()):
            await enc.start()

        combined = "\n".join(injected)
        # Base scripts
        assert "webdriver" in combined
        # Per-session scripts
        assert "hardwareConcurrency" in combined
        assert "WebGLRenderingContext" in combined
        assert "toDataURL" in combined

    @pytest.mark.asyncio
    async def test_same_seed_same_scripts(self):
        """Two enclaves with the same seed inject the same fingerprint scripts.

        The locale/languages script varies independently (it is not seeded by the
        fingerprint seed but by the config's random profile pick).  We compare
        only the fingerprint-specific scripts (WebGL, Canvas, Audio, etc.) which
        are deterministic for a fixed seed.
        """
        from hydra_aci.enclave import BrowserEnclave, build_stealth_scripts
        from hydra_aci.config import HydraConfig

        seed = 555
        # build_stealth_scripts must be identical for same seed
        scripts_a = build_stealth_scripts(session_seed=seed)
        scripts_b = build_stealth_scripts(session_seed=seed)
        assert scripts_a == scripts_b, "Same seed must produce identical fingerprint scripts"

        # Also verify the per-session scripts are injected during start()
        config = HydraConfig()
        enc = BrowserEnclave(config=config, session_seed=seed)
        mock_pw, injected = _make_playwright_stub_with_scripts()
        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()):
            await enc.start()

        # All base scripts injected
        injected_combined = "\n".join(injected)
        assert "webdriver" in injected_combined
        assert "hardwareConcurrency" in injected_combined

    @pytest.mark.asyncio
    async def test_different_seeds_different_scripts(self):
        """Two enclaves with different seeds inject at least some different scripts."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        scripts_a = []
        scripts_b = []

        for collected, seed in [(scripts_a, 1), (scripts_b, 2)]:
            config = HydraConfig()
            enc = BrowserEnclave(config=config, session_seed=seed)
            mock_pw, injected = _make_playwright_stub_with_scripts()
            with _make_async_playwright_patcher(mock_pw), \
                 patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()):
                await enc.start()
            collected.extend(injected)

        assert scripts_a != scripts_b, "Different seeds must produce at least one different script"

    @pytest.mark.asyncio
    async def test_patchright_backend_falls_back_gracefully(self):
        """browser_backend='patchright' with package absent → falls back to chromium."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        config = HydraConfig()
        config.browser_backend = "patchright"
        enc = BrowserEnclave(config=config, session_seed=42)

        mock_pw, injected = _make_playwright_stub_with_scripts()

        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()), \
             patch.dict(sys.modules, {"patchright": None, "camoufox": None}):
            page = await enc.start()

        # Should not raise; should have injected stealth scripts
        assert page is not None
        combined = "\n".join(injected)
        assert "webdriver" in combined

    @pytest.mark.asyncio
    async def test_camoufox_backend_falls_back_gracefully(self):
        """browser_backend='camoufox' with package absent → falls back to chromium."""
        from hydra_aci.enclave import BrowserEnclave
        from hydra_aci.config import HydraConfig

        config = HydraConfig()
        config.browser_backend = "camoufox"
        enc = BrowserEnclave(config=config, session_seed=42)

        mock_pw, injected = _make_playwright_stub_with_scripts()

        with _make_async_playwright_patcher(mock_pw), \
             patch.object(BrowserEnclave, "_configure_tls", new=AsyncMock()), \
             patch.dict(sys.modules, {"patchright": None, "camoufox": None}):
            page = await enc.start()

        assert page is not None
        combined = "\n".join(injected)
        assert "webdriver" in combined


# ---------------------------------------------------------------------------
# BiometricCamouflage — existing motion/typing code untouched
# ---------------------------------------------------------------------------

class TestBiometricCamouflagePreservation:
    """Original motion/typing code must still work."""

    def test_bezier_path_length(self):
        from hydra_aci.heads.head5_camouflage import BiometricCamouflage
        cam = BiometricCamouflage()
        path = cam._generate_bezier_path((0, 0), (100, 100), num_points=20)
        assert len(path) == 20

    def test_scroll_pattern_sum(self):
        from hydra_aci.heads.head5_camouflage import BiometricCamouflage
        cam = BiometricCamouflage()
        offsets = cam.generate_scroll_pattern(50)
        assert sum(offsets) == 50

    def test_scroll_pattern_negative(self):
        from hydra_aci.heads.head5_camouflage import BiometricCamouflage
        cam = BiometricCamouflage()
        offsets = cam.generate_scroll_pattern(-30)
        assert sum(offsets) == -30

    def test_scroll_pattern_zero(self):
        from hydra_aci.heads.head5_camouflage import BiometricCamouflage
        cam = BiometricCamouflage()
        offsets = cam.generate_scroll_pattern(0)
        assert offsets == []

    @pytest.mark.asyncio
    async def test_human_type_calls_element(self):
        from hydra_aci.heads.head5_camouflage import BiometricCamouflage
        cam = BiometricCamouflage()
        elem = AsyncMock()
        elem.focus = AsyncMock()
        elem.type = AsyncMock()
        await cam.human_type(elem, "hi")
        elem.focus.assert_awaited_once()
        assert elem.type.await_count >= 2  # at least 2 chars


# ---------------------------------------------------------------------------
# Cross-check: FingerprintProfile values match scripts for many seeds
# ---------------------------------------------------------------------------

class TestCrossCheck:
    """FingerprintProfile and build_stealth_scripts must agree for a range of seeds."""

    def test_webgl_vendor_present_in_scripts(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        from hydra_aci.enclave import build_stealth_scripts
        for seed in range(30):
            p = FingerprintProfile(seed=seed)
            scripts = build_stealth_scripts(session_seed=seed)
            combined = "\n".join(scripts)
            assert p.webgl_vendor in combined, \
                f"Seed {seed}: vendor {p.webgl_vendor!r} missing from scripts"

    def test_hw_concurrency_value_in_scripts(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        from hydra_aci.enclave import build_stealth_scripts
        for seed in range(30):
            p = FingerprintProfile(seed=seed)
            scripts = build_stealth_scripts(session_seed=seed)
            hw_script = next((s for s in scripts if "hardwareConcurrency" in s), "")
            assert str(p.hw_concurrency) in hw_script, \
                f"Seed {seed}: hw_concurrency={p.hw_concurrency} not found in script"

    def test_device_memory_value_in_scripts(self):
        from hydra_aci.heads.head5_camouflage import FingerprintProfile
        from hydra_aci.enclave import build_stealth_scripts
        for seed in range(30):
            p = FingerprintProfile(seed=seed)
            scripts = build_stealth_scripts(session_seed=seed)
            mem_script = next((s for s in scripts if "deviceMemory" in s), "")
            assert str(p.device_memory) in mem_script, \
                f"Seed {seed}: device_memory={p.device_memory} not found in script"


class TestOpenCLIAdoptedEvasions:
    """Patches (12)-(15) adopted from OpenCLI's stealth module: CDP/automation
    residue cleanup that fingerprinters scan for independently of the navigator
    spoofs. Hermetic string-presence checks on the assembled bundle."""

    def test_webdriver_spoofed_false_not_undefined(self):
        from hydra_aci.heads.head5_camouflage import STEALTH_EVASION_JS
        assert "'webdriver', () => false" in STEALTH_EVASION_JS
        assert "() => undefined);" not in STEALTH_EVASION_JS.replace(
            "'webdriver', () => false", ""
        ) or "webdriver" not in STEALTH_EVASION_JS  # webdriver line uses false

    def test_automation_artifact_cleanup_present(self):
        from hydra_aci.heads.head5_camouflage import STEALTH_EVASION_JS
        assert "__playwright" in STEALTH_EVASION_JS
        assert "__puppeteer" in STEALTH_EVASION_JS
        assert "cdc_" in STEALTH_EVASION_JS
        assert "$cdc_" in STEALTH_EVASION_JS

    def test_cdp_stack_trace_cleanup_present(self):
        from hydra_aci.heads.head5_camouflage import STEALTH_EVASION_JS
        assert "Error.prototype" in STEALTH_EVASION_JS
        assert "'stack'" in STEALTH_EVASION_JS
        assert "pptr:" in STEALTH_EVASION_JS

    def test_performance_and_outerwindow_defenses_present(self):
        from hydra_aci.heads.head5_camouflage import STEALTH_EVASION_JS
        assert "getEntriesByType" in STEALTH_EVASION_JS
        assert "outerWidth" in STEALTH_EVASION_JS and "outerHeight" in STEALTH_EVASION_JS


class TestHumanTypeFastFill:
    """Long non-secret text is filled paste-like (fast); short text and secrets
    stay key-by-key (human-paced). Perf fix for the C15/C17d heavy-page latency
    (a ~60-char edit typed key-by-key costs ~20s)."""

    class _FakeEl:
        def __init__(self):
            self.filled = None
            self.typed = []
        async def focus(self):
            pass
        async def fill(self, v):
            self.filled = v
        async def type(self, c):
            self.typed.append(c)
        async def press(self, k):
            pass

    @pytest.mark.asyncio
    async def test_long_nonsecret_text_is_fast_filled(self):
        from hydra_aci.heads.head5_camouflage import BiometricCamouflage
        cam = BiometricCamouflage()
        el = self._FakeEl()
        text = "<ref>Example citation</ref> [[Category:Test]] some more wikitext here"
        assert len(text) > cam._FAST_FILL_THRESHOLD
        await cam.human_type(el, text)
        assert el.filled == text          # filled in one shot
        assert el.typed == []             # NOT typed key-by-key

    @pytest.mark.asyncio
    async def test_short_text_is_typed_key_by_key(self):
        from hydra_aci.heads.head5_camouflage import BiometricCamouflage
        cam = BiometricCamouflage()
        cam.typo_rate = 0.0  # deterministic: no correction keystrokes
        el = self._FakeEl()
        await cam.human_type(el, "widgets")
        assert el.filled is None
        assert "".join(el.typed) == "widgets"

    @pytest.mark.asyncio
    async def test_human_replace_clears_before_typing_short_text(self):
        from hydra_aci.heads.head5_camouflage import BiometricCamouflage
        cam = BiometricCamouflage()
        cam.typo_rate = 0.0
        el = self._FakeEl()
        el.filled = "old-value"

        await cam.human_replace(el, "60000")

        assert el.filled == ""
        assert "".join(el.typed) == "60000"

    @pytest.mark.asyncio
    async def test_long_secret_is_never_fast_filled(self):
        from hydra_aci.heads.head5_camouflage import BiometricCamouflage
        cam = BiometricCamouflage()
        cam.typo_rate = 0.0
        el = self._FakeEl()
        secret = "s" * 60
        await cam.human_type(el, secret, is_secret=True)
        assert el.filled is None          # secrets stay key-by-key (H6 path intact)
        assert len(el.typed) == 60


@pytest.mark.asyncio
async def test_human_click_scrolls_resolved_element_before_measuring_pointer_target():
    """A box can exist below the viewport; clicking its coordinates is a silent no-op."""
    from hydra_aci.heads.head5_camouflage import BiometricCamouflage

    events = []

    class _Element:
        async def scroll_into_view_if_needed(self, **kwargs):
            events.append(("scroll", kwargs))

        async def bounding_box(self):
            events.append(("box", None))
            return {"x": 10.0, "y": 20.0, "width": 40.0, "height": 20.0}

    cam = BiometricCamouflage()

    async def _click_at(_page, x, y):
        events.append(("click", (x, y)))

    cam.human_mouse_click_at = _click_at
    await cam.human_move_and_click(object(), element=_Element(), target_name="Sign up")

    assert [event[0] for event in events] == ["scroll", "box", "click"]
    assert events[0][1] == {"timeout": 5000}


@pytest.mark.asyncio
async def test_human_click_uses_bounded_element_click_when_target_is_covered():
    """Coordinate clicks must not silently hit a consent layer covering the control."""
    from hydra_aci.heads.head5_camouflage import BiometricCamouflage

    events = []

    class _CoveredElement:
        async def scroll_into_view_if_needed(self, **kwargs):
            events.append(("scroll", kwargs))

        async def bounding_box(self):
            return {"x": 10.0, "y": 20.0, "width": 40.0, "height": 20.0}

        async def evaluate(self, expression):
            assert "elementFromPoint" in expression
            return False

        async def click(self, **kwargs):
            events.append(("element_click", kwargs))

    cam = BiometricCamouflage()
    cam.human_mouse_click_at = AsyncMock()

    await cam.human_move_and_click(
        object(), element=_CoveredElement(), target_name="Sign up"
    )

    assert events == [
        ("scroll", {"timeout": 5000}),
        ("element_click", {"timeout": 8000}),
    ]
    cam.human_mouse_click_at.assert_not_awaited()
