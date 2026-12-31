"""A model that replies from a script, through the real prompt and validation path.

Why: the spine, the executor and these tests need the four calls without a
model. Unlike a stub of the port, this one renders the same blocks and validates
the same way as a real provider, records every prompt, and reports usage with
the stable prefix counted as cached once seen.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..ports import ModelUsage
from .prompts import CallKind, Prompt
from .providers import BaseProvider, Completion, ModelUnavailable

Script = Mapping[CallKind, Sequence[str]] | Callable[[Prompt], str]


class ScriptedProvider(BaseProvider):
    name = "scripted"

    def __init__(self, script: Script, *, supports_images: bool = False, latency_ms: int = 0,
                 finish: str | None = None, programs: bool = False) -> None:
        super().__init__()
        self.supports_programs = programs  # a script answers the plan language unless told otherwise
        self.finish = finish  # "length" scripts a cut-off reply
        self.supports_images = supports_images
        self.latency_ms = latency_ms
        self.prompts: list[Prompt] = []
        self.grammars: list[str | None] = []
        self._seen: set[tuple[str, ...]] = set()
        self._queues = None if callable(script) else {k: list(v) for k, v in script.items()}
        self._reply = script if callable(script) else None
        # it steps only when the script holds steps; a callable script is told apart by ``supports_steps``
        self.supports_steps = not callable(script) and CallKind.STEP in script

    async def complete(self, prompt: Prompt, *, schema: Mapping[str, Any] | None = None, grammar: str | None = None,
                       max_tokens: int, image: bytes | None = None) -> Completion:
        self.prompts.append(prompt)
        self.grammars.append(grammar)
        if self._reply is not None:
            text = self._reply(prompt)
        else:
            queue = (self._queues or {}).get(prompt.kind)
            if not queue:
                raise ModelUnavailable(f"no scripted {prompt.kind.value} reply left")
            text = queue.pop(0)
        stable = len(prompt.system) // 4
        cached = stable if prompt.stable in self._seen else 0
        self._seen.add(prompt.stable)
        usage = ModelUsage(input_tokens=stable + len(prompt.variable) // 4, cached_input_tokens=cached,
                           output_tokens=len(text) // 4, requests=1, wall_ms=self.latency_ms)
        return Completion(text, usage, self.finish)
