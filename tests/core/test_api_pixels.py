"""The pixel rung end to end (§12.5) on a page drawn on a canvas, with a scripted model that "sees".

The scripted model proves the wiring only: what a real model can read in the crop is measured apart.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hydra_aci.core import api
from hydra_aci.core.model.prompts import CallKind
from hydra_aci.core.model.scripted import ScriptedProvider
from hydra_aci.core.schema import RunStatus, Rung

from page.page_testing import LocalSite, chromium_installed

# A total that exists only as pixels, and a drawn button that writes a code into the page when pressed.
CANVAS = """<!doctype html><title>Meter</title><main><h1>Meter</h1><p id=out></p>
<canvas id=c width=600 height=300></canvas></main>
<script>
const c = document.getElementById('c'), g = c.getContext('2d');
g.fillStyle = '#fff'; g.fillRect(0, 0, 600, 300); g.fillStyle = '#000'; g.font = 'bold 48px sans-serif';
g.fillText('Total: 4711', 40, 90);
g.fillStyle = '#06c'; g.fillRect(350, 180, 200, 80); g.fillStyle = '#fff'; g.font = 'bold 28px sans-serif';
g.fillText('Show code', 375, 230);
c.addEventListener('click', e => { if (e.offsetX > 350 && e.offsetY > 180)
  document.getElementById('out').textContent = 'Code QZ88'; });
</script>"""


@pytest.fixture
def site() -> Iterator[LocalSite]:
    if not chromium_installed():
        pytest.skip("Chromium is not installed")
    server = LocalSite("127.0.0.1")
    server.add("/meter", CANVAS)
    yield server
    server.close()


class Seeing(ScriptedProvider):
    """Answers by what it is asked; the drawn button is at (450, 220) of the 600 x 300 canvas."""

    def __init__(self, *, extract: str, press: bool) -> None:
        super().__init__(self._say, supports_images=True)
        self.read, self.press = extract, press
        self.images: list[bytes] = []

    async def complete(self, prompt: Any, *, image: bytes | None = None, **options: Any) -> Any:
        if image is not None:
            self.images.append(image)
        return await super().complete(prompt, image=image, **options)

    def _say(self, prompt: Any) -> str:
        if prompt.kind is CallKind.EXTRACT:
            if "picture" in prompt.system:
                return json.dumps({"value": self.read or None})
            return json.dumps({"value": "QZ88" if self.press else None})  # only what the page's text holds
        if prompt.kind is CallKind.CHOOSE:
            nothing = {"choice": "none", "expect": {"kind": "none", "value": "", "role": ""}}
            if not self.press:  # as a real model did: nothing fits on the page, the picture has the answer
                seen = {**nothing, "choice": "done", "point": [500, 500]}
                return json.dumps(seen if "The picture shows" in prompt.variable else nothing)
            if "Code QZ88" in self.pressed:
                return json.dumps({**nothing, "choice": "done"} if "finish" in prompt.variable else nothing)
            if "The picture shows" in prompt.variable:
                self.pressed += "Code QZ88"
                # the crop is the canvas padded by 16 px (cut at the viewport's left edge)
                return json.dumps({"choice": "none", "point": [756, 725],
                                   "expect": {"kind": "text", "value": "Code QZ88", "role": ""}})
            return json.dumps(nothing)
        return "none"

    pressed = ""


async def _run(model: Seeing, site: LocalSite, tmp_path: Path, goal: str) -> tuple[Any, list[Any]]:
    url = site.base + "/meter"
    tasks: set[str] = set()
    async with api.Hydra(model, store_path=tmp_path / "store.db", allow=api.named_private_destination(url),
                         on_event=lambda event: tasks.add(event.task or "")) as hydra:
        result = await hydra.run(f"{goal} ({url})", url)
        found = [e for task in tasks - {""} for e in await hydra.store.evidence_for_task(task)]
    return result, found


@pytest.mark.asyncio
async def test_a_value_drawn_on_a_canvas_is_read_with_its_crop_and_never_verified(
        site: LocalSite, tmp_path: Path) -> None:
    model = Seeing(extract="4711", press=False)
    result, evidence = await _run(model, site, tmp_path, "What total does the meter show?")

    assert result.answer is not None and [v.value for v in result.answer.values] == ["4711"]
    assert result.status is RunStatus.PARTIAL, result.causes
    assert any("picture" in c.detail for c in result.causes)
    asked = [p.variable for p in model.prompts if p.kind is CallKind.EXTRACT]
    assert asked and all("What total does the meter show?" in text for text in asked)  # not a bare "answer"
    read = next(e for e in evidence if e.id == result.answer.values[0].evidence)
    assert read.rung is Rung.L0 and read.source.file is not None
    crop = Path(read.source.file).read_bytes()
    assert crop.startswith(b"\x89PNG") and crop in model.images
    width, height = (int.from_bytes(crop[at:at + 4], "big") for at in (16, 20))
    assert max(width, height) <= 1024 and width < 700 and height < 400  # the canvas region, not the screen


@pytest.mark.asyncio
async def test_a_drawn_button_is_pointed_at_checked_and_no_coordinates_are_kept(
        site: LocalSite, tmp_path: Path) -> None:
    model = Seeing(extract="", press=True)
    result, evidence = await _run(model, site, tmp_path, "Show the code on the meter.")

    press = next(e for e in evidence if e.action.verb == "click" and e.rung is Rung.L0)
    assert press.check.post is not None and press.check.post.value == "passed", press.check
    assert press.observed.element is not None and press.source.file is not None
    stored = (tmp_path / "store.db").read_bytes()
    assert b'"point"' not in stored  # the element is described; the place pressed is not stored
    # The code is now in the page's own text, so it is read there and can be verified.
    assert result.status is RunStatus.VERIFIED, result.causes
    assert result.answer is not None and [v.value for v in result.answer.values] == ["QZ88"]


@pytest.mark.asyncio
async def test_a_model_that_cannot_read_pictures_never_gets_one(site: LocalSite, tmp_path: Path) -> None:
    model = Seeing(extract="4711", press=False)
    model.supports_images = False
    result, _ = await _run(model, site, tmp_path, "What total does the meter show?")

    assert model.images == [] and result.status is not RunStatus.VERIFIED
    assert not (result.answer and result.answer.values)
