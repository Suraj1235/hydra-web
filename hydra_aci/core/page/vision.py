"""The pixel rung's eyes (§12.5): a crop of the region a step concerns, and the way back to the page.

Why here: a chart on a canvas or a control that is only a picture has nothing in
the page's structure. The model gets a crop, never more, with the controls inside
it boxed and numbered; its answer becomes an element description, and the point it
used is never stored. The crop is kept beside the store as the step's evidence.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
from pathlib import Path
from typing import cast

from ..ports import ElementCandidate, Page
from ..spine.interfaces import Look
from . import verbs
from .page import HydraPage

__all__ = ["PageVision"]


class PageVision:
    """:class:`hydra_aci.core.spine.PointResolver` over a :class:`HydraPage` (the main frame only)."""

    def __init__(self, folder: Path | None = None) -> None:
        self._folder = folder

    async def look(self, page: Page) -> Look | None:
        tab = cast(HydraPage, page)
        found = await tab.call_main("pixelRegion")
        if not found:
            return None
        x, y, width, height = found["region"]
        boxes, rects = [], []
        for box in found["boxes"]:
            candidate = await self._candidate(tab, box["ref"])
            if candidate is not None:
                boxes.append(candidate)
                rects.append(box["rect"])
        await tab.call_main("drawBoxes", rects)
        try:
            image = await tab.screenshot(region=(x, y, width, height))
        finally:
            await tab.call_main("drawBoxes", [])
        return Look(image, (x, y, width, height), tuple(boxes))

    async def element_at(self, page: Page, point: tuple[int, int]) -> ElementCandidate | None:
        tab = cast(HydraPage, page)
        ref = await tab.call_main("refAtPoint", *point)
        return await self._candidate(tab, ref) if ref else None

    async def click(self, page: Page, point: tuple[int, int]) -> None:
        tab = cast(HydraPage, page)
        async with tab.act_lock:
            await tab.mark("click")
            with contextlib.suppress(verbs.Refused):  # the postcondition says whether it did anything
                await verbs.click_at(tab, *point)

    def keep(self, image: bytes) -> str:
        """The crop as a file only the person can read; the name is its hash."""

        if self._folder is None:
            self._folder = Path(tempfile.mkdtemp(prefix="hydra-crops-"))
        self._folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self._folder / f"{hashlib.sha256(image).hexdigest()[:32]}.png"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(image)
        return str(path)

    @staticmethod
    async def _candidate(page: HydraPage, ref: str) -> ElementCandidate | None:
        frame = page.frames.get("")
        if frame is None:
            return None
        raw = await page.frames.call(frame, "describeRef", ref)
        descriptor = page.descriptor(frame, raw["d"]) if raw else None
        if descriptor is None:
            return None
        state = raw.get("s") or {}
        return ElementCandidate(handle=page.register(frame, ref, descriptor), descriptor=descriptor,
                                value=state.get("value"), text=descriptor.name,
                                options=tuple(state.get("options", ())))
