from __future__ import annotations

import ast
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.challenges.local import local_solver
from hydra_aci.heads.head5_camouflage import BiometricCamouflage


ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN_MUTATORS = {
    "blur",
    "check",
    "clear",
    "click",
    "dblclick",
    "dispatch_event",
    "drag_to",
    "fill",
    "focus",
    "hover",
    "press",
    "select_option",
    "set_checked",
    "set_input_files",
    "tap",
    "type",
    "uncheck",
}


class _Locator:
    def __init__(self, name: str, *, href: str | None = None) -> None:
        self.name = name
        self.href = href
        self.calls: list[tuple[str, object]] = []

    async def wait_for(self, **kwargs) -> None:
        self.calls.append(("wait_for", kwargs))

    async def get_attribute(self, name: str) -> str | None:
        self.calls.append(("get_attribute", name))
        return self.href

    async def bounding_box(self):
        return None

    async def focus(self) -> None:
        self.calls.append(("focus", None))

    async def click(self, **kwargs) -> None:
        self.calls.append(("click", kwargs))

    async def fill(self, value: str) -> None:
        self.calls.append(("fill", value))

    async def type(self, value: str) -> None:
        self.calls.append(("type", value))

    async def press(self, key: str) -> None:
        self.calls.append(("press", key))

    async def set_input_files(self, paths) -> None:
        self.calls.append(("set_input_files", paths))


class _Frame:
    def __init__(self, locators: dict[str, _Locator]) -> None:
        self.locators = locators
        self.lookups: list[str] = []

    def locator(self, selector: str) -> _Locator:
        self.lookups.append(selector)
        return self.locators[selector]


@pytest.mark.asyncio
async def test_h5_locator_actuators_resolve_frame_scopes() -> None:
    click_target = _Locator("click")
    fill_target = _Locator("fill")
    press_target = _Locator("press")
    upload_target = _Locator("upload")
    frame = _Frame(
        {
            "#click": click_target,
            "#fill": fill_target,
            "#press": press_target,
            "#upload": upload_target,
        }
    )
    camouflage = BiometricCamouflage()

    await camouflage.human_click_locator(
        SimpleNamespace(), frame, selector="#click", target_name="challenge"
    )
    await camouflage.human_fill_locator(
        frame, "x" * 41, selector="#fill"
    )
    await camouflage.human_press_locator(frame, "Enter", selector="#press")
    await camouflage.human_set_input_files_locator(
        frame, ["C:/allowed/input.pdf"], selector="#upload"
    )

    assert frame.lookups == ["#click", "#fill", "#press", "#upload"]
    assert click_target.calls == [("click", {"timeout": 8000})]
    assert fill_target.calls == [("focus", None), ("fill", "x" * 41)]
    assert press_target.calls == [("press", "Enter")]
    assert upload_target.calls == [
        ("set_input_files", ["C:/allowed/input.pdf"])
    ]


@pytest.mark.asyncio
async def test_h5_select_prefers_visible_label_then_falls_back_to_value() -> None:
    calls: list[dict[str, str]] = []

    class _SelectPage:
        async def select_option(self, selector: str, **kwargs):
            assert selector == "#state"
            calls.append(dict(kwargs))
            if "label" in kwargs:
                return []
            return ["ca"]

    camouflage = BiometricCamouflage()
    result = await camouflage.human_select_option(
        _SelectPage(), "#state", "ca"
    )

    assert result == ["ca"]
    assert calls == [{"label": "ca"}, {"value": "ca"}]


@pytest.mark.asyncio
async def test_h5_governed_page_routes_mouse_and_nested_locator_mutations() -> None:
    raw_locator = _Locator("nested")
    raw_frame = _Frame({"#target": raw_locator})
    raw_page = SimpleNamespace(
        mouse=SimpleNamespace(),
        frame_locator=lambda _selector: raw_frame,
    )
    camouflage = BiometricCamouflage()
    camouflage.human_move_pointer = AsyncMock()
    camouflage.human_mouse_click_at = AsyncMock()
    camouflage.human_click_locator = AsyncMock()
    camouflage.human_set_input_files_locator = AsyncMock()

    governed = camouflage.govern_page_actions(raw_page)
    await governed.mouse.move(10, 20)
    await governed.mouse.click(30, 40, delay=999)
    await governed.frame_locator("iframe").locator("#target").click()
    await governed.frame_locator("iframe").locator("#target").set_input_files(
        ["C:/allowed/input.pdf"]
    )

    camouflage.human_move_pointer.assert_awaited_once_with(raw_page, 10, 20)
    camouflage.human_mouse_click_at.assert_awaited_once_with(raw_page, 30, 40)
    camouflage.human_click_locator.assert_awaited_once_with(
        raw_page, raw_locator, target_name=""
    )
    camouflage.human_set_input_files_locator.assert_awaited_once_with(
        raw_locator, ["C:/allowed/input.pdf"]
    )
    assert raw_locator.calls == []
    with pytest.raises(AttributeError, match="keyboard is not exposed"):
        _ = governed.keyboard


def _preview_page():
    return SimpleNamespace(
        mouse=SimpleNamespace(
            move=AsyncMock(),
            click=AsyncMock(),
            down=AsyncMock(),
            up=AsyncMock(),
        ),
        keyboard=SimpleNamespace(
            down=AsyncMock(),
            up=AsyncMock(),
            insert_text=AsyncMock(),
        ),
        set_viewport_size=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_preview_pointer_input_is_dispatched_only_inside_h5() -> None:
    page = _preview_page()
    camouflage = BiometricCamouflage()
    camouflage.human_move_pointer = AsyncMock()
    camouflage.human_mouse_click_at = AsyncMock()

    await camouflage.apply_preview_input(
        page, {"type": "pointer", "action": "move", "x": 10, "y": 20}
    )
    camouflage.human_move_pointer.assert_awaited_once_with(page, 10.0, 20.0)

    await camouflage.apply_preview_input(
        page,
        {
            "type": "pointer",
            "action": "click",
            "x": 30,
            "y": 40,
            "button": "right",
            "click_count": 2,
        },
    )
    camouflage.human_mouse_click_at.assert_awaited_once_with(
        page, 30.0, 40.0, button="right", click_count=2
    )

    camouflage.human_move_pointer.reset_mock()
    await camouflage.apply_preview_input(
        page,
        {"type": "pointer", "action": "down", "x": 50, "y": 60},
    )
    camouflage.human_move_pointer.assert_awaited_once_with(page, 50.0, 60.0)
    page.mouse.down.assert_awaited_once_with(button="left")

    camouflage.human_move_pointer.reset_mock()
    await camouflage.apply_preview_input(
        page,
        {"type": "pointer", "action": "up", "x": 50, "y": 60},
    )
    camouflage.human_move_pointer.assert_awaited_once_with(page, 50.0, 60.0)
    page.mouse.up.assert_awaited_once_with(button="left")


@pytest.mark.asyncio
async def test_preview_keyboard_scroll_resize_and_text_redaction(caplog) -> None:
    page = _preview_page()
    camouflage = BiometricCamouflage()
    camouflage.human_press_key = AsyncMock()
    camouflage.human_scroll = AsyncMock()

    await camouflage.apply_preview_input(
        page, {"type": "keyboard", "action": "press", "key": "Control+A"}
    )
    await camouflage.apply_preview_input(
        page, {"type": "keyboard", "action": "down", "key": "Shift"}
    )
    await camouflage.apply_preview_input(
        page, {"type": "keyboard", "action": "up", "key": "Shift"}
    )
    await camouflage.apply_preview_input(
        page,
        {"type": "keyboard", "action": "text", "text": "PAYMENT_CANARY"},
    )
    await camouflage.apply_preview_input(
        page, {"type": "scroll", "delta_x": 5, "delta_y": 250}
    )
    await camouflage.apply_preview_input(
        page, {"type": "resize", "width": 1280, "height": 720}
    )

    camouflage.human_press_key.assert_awaited_once_with(page, "Control+A")
    page.keyboard.down.assert_awaited_once_with("Shift")
    page.keyboard.up.assert_awaited_once_with("Shift")
    page.keyboard.insert_text.assert_awaited_once_with("PAYMENT_CANARY")
    camouflage.human_scroll.assert_awaited_once_with(page, 5, 250)
    page.set_viewport_size.assert_awaited_once_with(
        {"width": 1280, "height": 720}
    )
    assert "PAYMENT_CANARY" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    [
        {},
        {"type": "unknown"},
        {"type": "pointer", "action": "move", "x": float("nan"), "y": 1},
        {
            "type": "pointer",
            "action": "click",
            "x": 1,
            "y": 1,
            "button": "back",
        },
        {"type": "keyboard", "action": "press", "key": ""},
        {"type": "keyboard", "action": "text", "text": 123},
        {"type": "scroll", "delta_x": 0, "delta_y": float("inf")},
        {"type": "resize", "width": 0, "height": 720},
    ],
)
async def test_preview_input_rejects_malformed_events(event) -> None:
    page = _preview_page()
    camouflage = BiometricCamouflage()

    with pytest.raises(ValueError):
        await camouflage.apply_preview_input(page, event)

    page.mouse.down.assert_not_awaited()
    page.mouse.up.assert_not_awaited()
    page.keyboard.down.assert_not_awaited()
    page.keyboard.up.assert_not_awaited()
    page.keyboard.insert_text.assert_not_awaited()
    page.set_viewport_size.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_pointer_fails_before_moving_when_backend_cannot_actuate() -> None:
    page = SimpleNamespace(mouse=SimpleNamespace())
    camouflage = BiometricCamouflage()
    camouflage.human_move_pointer = AsyncMock()

    with pytest.raises(ValueError, match="cannot apply pointer down"):
        await camouflage.apply_preview_input(
            page,
            {"type": "pointer", "action": "down", "x": 50, "y": 60},
        )

    camouflage.human_move_pointer.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["move", "click"])
async def test_preview_pointer_validates_backend_before_h5_dispatch(action: str) -> None:
    page = SimpleNamespace(mouse=SimpleNamespace())
    camouflage = BiometricCamouflage()
    camouflage.human_move_pointer = AsyncMock()
    camouflage.human_mouse_click_at = AsyncMock()

    with pytest.raises(ValueError, match=f"cannot apply pointer {action}"):
        await camouflage.apply_preview_input(
            page,
            {"type": "pointer", "action": action, "x": 50, "y": 60},
        )

    camouflage.human_move_pointer.assert_not_awaited()
    camouflage.human_mouse_click_at.assert_not_awaited()


class _RecaptchaPage:
    def __init__(self, final_token: str, *, challenge_open: bool = False) -> None:
        self.anchor = _Frame({"#recaptcha-anchor": _Locator("checkbox")})
        self.challenge = _Frame(
            {
                "#recaptcha-audio-button": _Locator("audio"),
                ".rc-audiochallenge-tdownload-link": _Locator(
                    "download", href="https://captcha.test/audio.mp3"
                ),
                "#audio-response": _Locator("response"),
                "#recaptcha-verify-button": _Locator("verify"),
            }
        )
        self._tokens = iter([final_token] if challenge_open else ["", final_token])
        self.challenge_open = challenge_open

    def frame_locator(self, selector: str) -> _Frame:
        return self.anchor if "anchor" in selector else self.challenge

    def locator(self, _selector: str):
        return SimpleNamespace(
            is_visible=AsyncMock(return_value=self.challenge_open)
        )

    async def evaluate(self, _script: str):
        return next(self._tokens)


class _RecordingCamouflage:
    def __init__(self) -> None:
        self.actions: list[tuple[str, str]] = []

    async def human_click_locator(
        self, _page, scope, *, selector=None, target_name=""
    ) -> None:
        target = scope.locator(selector) if selector else scope
        self.actions.append(("click", target.name))

    async def human_fill_locator(
        self, scope, value: str, *, selector=None, is_secret=False
    ) -> None:
        target = scope.locator(selector) if selector else scope
        self.actions.append(("fill", f"{target.name}:{value}"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("final_token", "expected_outcome"),
    [
        ("v" * 24, "SOLVED"),
        ("", "ATTEMPTED_NOT_VERIFIED"),
    ],
)
async def test_recaptcha_audio_mutations_are_dispatched_through_h5(
    monkeypatch, final_token: str, expected_outcome: str
) -> None:
    solver = local_solver.LocalChallengeSolver()
    page = _RecaptchaPage(final_token)
    camouflage = _RecordingCamouflage()

    async def no_sleep(_delay: float) -> None:
        return None

    async def fake_download(_page, _url: str) -> str:
        return "missing-test-audio.mp3"

    monkeypatch.setattr(local_solver.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(solver, "_download_audio", fake_download)
    monkeypatch.setattr(solver, "_transcribe", lambda _path: "seven")

    outcome = await solver.solve_on_page(
        page,
        SimpleNamespace(kind=SimpleNamespace(value="recaptcha_v2")),
        camouflage,
    )

    assert outcome is getattr(local_solver.LocalChallengeOutcome, expected_outcome)
    assert camouflage.actions == [
        ("click", "checkbox"),
        ("click", "audio"),
        ("fill", "response:seven"),
        ("click", "verify"),
    ]


@pytest.mark.asyncio
async def test_invisible_recaptcha_with_open_puzzle_skips_missing_checkbox(
    monkeypatch,
) -> None:
    """Invisible v2 launches its bframe during submit and has no interactive
    checkbox. The local solver must enter the open puzzle directly."""
    solver = local_solver.LocalChallengeSolver()
    page = _RecaptchaPage("v" * 24, challenge_open=True)
    camouflage = _RecordingCamouflage()

    async def no_sleep(_delay: float) -> None:
        return None

    async def fake_download(_page, _url: str) -> str:
        return "missing-test-audio.mp3"

    monkeypatch.setattr(local_solver.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(solver, "_download_audio", fake_download)
    monkeypatch.setattr(solver, "_transcribe", lambda _path: "seven")

    outcome = await solver.solve_on_page(
        page,
        SimpleNamespace(kind=SimpleNamespace(value="recaptcha_v2")),
        camouflage,
    )

    assert outcome is local_solver.LocalChallengeOutcome.SOLVED
    assert camouflage.actions == [
        ("click", "audio"),
        ("fill", "response:seven"),
        ("click", "verify"),
    ]


@pytest.mark.asyncio
async def test_hcaptcha_driver_receives_only_the_h5_governed_page(monkeypatch) -> None:
    raw_page = SimpleNamespace(evaluate=AsyncMock(return_value="t" * 24))
    governed_page = SimpleNamespace(name="h5-governed")
    camouflage = SimpleNamespace(
        govern_page_actions=Mock(return_value=governed_page)
    )
    seen: dict[str, object] = {}

    class Agent:
        async def run(self) -> None:
            seen["ran"] = True

    def agent_factory(page):
        seen["page"] = page
        return Agent()

    monkeypatch.setitem(
        sys.modules, "hcaptcha_challenger", SimpleNamespace(AgentV=agent_factory)
    )

    outcome = await local_solver.LocalChallengeSolver().solve_on_page(
        raw_page,
        SimpleNamespace(kind=SimpleNamespace(value="hcaptcha")),
        camouflage,
    )

    assert outcome is local_solver.LocalChallengeOutcome.SOLVED
    assert seen == {"page": governed_page, "ran": True}
    camouflage.govern_page_actions.assert_called_once_with(raw_page)


@pytest.mark.asyncio
async def test_compound_submit_uses_h5_for_click_and_enter_fallback() -> None:
    button = _Locator("submit")
    page_with_button = SimpleNamespace(
        query_selector=AsyncMock(return_value=button)
    )
    camouflage = SimpleNamespace(
        human_click_locator=AsyncMock(),
        human_press_locator=AsyncMock(),
    )
    executor = ActionExecutor(sdk=None)

    clicked = await executor._submit_form_click(
        page_with_button, {}, camouflage, None
    )

    assert clicked is True
    camouflage.human_click_locator.assert_awaited_once_with(
        page_with_button, button, target_name="form submit"
    )
    assert button.calls == []

    page_without_button = SimpleNamespace(
        query_selector=AsyncMock(return_value=None)
    )
    field = _Locator("field")
    pressed = await executor._submit_form_click(
        page_without_button, {}, camouflage, field
    )

    assert pressed is True
    camouflage.human_press_locator.assert_awaited_once_with(field, "Enter")
    assert field.calls == []


def _attribute_calls(node: ast.AST) -> list[tuple[str, int]]:
    return [
        (call.func.attr, call.lineno)
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
    ]


def test_scoped_non_h5_paths_have_no_direct_browser_mutators() -> None:
    solver_tree = ast.parse(
        (ROOT / "hydra_aci/challenges/local/local_solver.py").read_text(
            encoding="utf-8"
        )
    )
    solver_calls = _attribute_calls(solver_tree)
    solver_violations = [
        (name, line) for name, line in solver_calls if name in FORBIDDEN_MUTATORS
    ]

    executor_tree = ast.parse(
        (ROOT / "hydra_aci/action_executor.py").read_text(encoding="utf-8")
    )
    submit_node = next(
        node
        for node in ast.walk(executor_tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_submit_form_click"
    )
    submit_violations = [
        (name, line)
        for name, line in _attribute_calls(submit_node)
        if name in FORBIDDEN_MUTATORS
    ]

    # Read-only discovery is intentionally legal outside H5.
    assert {"frame_locator", "locator", "wait_for", "get_attribute"}.issubset(
        {name for name, _line in solver_calls}
    )
    assert solver_violations == []
    assert submit_violations == []
