"""The quarantined extractor until a local one is trained (§13.5.8, SPN-53/54).

Why quarantine: page text must not reach a call that can plan or act. This call
has no capabilities, sees only the span and the schema, and its reply survives
only if it is one value of the asked type.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..ports import ModelUsage
from ..schema import check_json_schema, schema_errors
from .prompts import CallKind, Prompt, extract_prompt, picture_prompt, read_prompt
from .providers import BaseProvider, ModelError, parse_json_object

SPAN_MAX_CHARS = 4_000
DATA_MAX_CHARS = 60_000  # a tool program's records: a long history, a few pages
READ_TOKENS = 4_000


class QuarantinedExtractor:
    """``ports.Extractor`` over a provider; returns ``None`` rather than guessing."""

    def __init__(self, provider: BaseProvider) -> None:
        self.provider = provider

    async def extract(self, span: str, schema: Mapping[str, Any], *, name: str) -> Any | None:
        value, _ = await self.extract_with_usage(span, schema, name=name)
        return value

    async def extract_image(self, image: bytes, schema: Mapping[str, Any], *, name: str) -> Any | None:
        """The same quarantine over a picture of a page region (§12.5), for a model that reads images."""

        if not self.provider.supports_images:
            return None
        value, _ = await self._ask(picture_prompt(schema, name), schema, image=image)
        return value

    async def extract_with_usage(self, span: str, schema: Mapping[str, Any], *, name: str) \
            -> tuple[Any | None, ModelUsage]:
        return await self._ask(extract_prompt(span[:SPAN_MAX_CHARS], schema, name), schema)

    async def read(self, question: str, data: str, schema: Mapping[str, Any]) -> tuple[Any | None, ModelUsage]:
        """A tool program's ``extract``: one typed value out of its data."""

        return await self._ask(read_prompt(question, data[:DATA_MAX_CHARS], schema), schema, tokens=READ_TOKENS)

    async def _ask(self, prompt: Prompt, schema: Mapping[str, Any], *, image: bytes | None = None,
                   tokens: int | None = None) -> tuple[Any | None, ModelUsage]:
        checked = dict(check_json_schema(schema))
        wrapper = {"type": "object", "properties": {"value": {"anyOf": [checked, {"type": "null"}]}},
                   "required": ["value"], "additionalProperties": False}
        try:
            reply = await self.provider.complete(prompt, schema=wrapper,
                                                 max_tokens=tokens or self.provider.max_tokens[CallKind.EXTRACT],
                                                 image=image)
        except ModelError as exc:
            return None, exc.usage
        try:
            value = parse_json_object(reply.text).get("value")
        except ValueError:
            return None, reply.usage
        if value is None or schema_errors(checked, value):
            return None, reply.usage
        return value, reply.usage
