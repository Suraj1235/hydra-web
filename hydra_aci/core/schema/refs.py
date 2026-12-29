"""References to values: the only way a plan or command step names a value.

Why (§11.4 "a parameter, never a literal personal value", SCH-20): a step may
point at a parameter, a goal input, a plan variable or a vault handle, never
carry a literal. A plan argument may also be a literal the model wrote, which
the plan check must trace to an allowed source (§17.3).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .base import Identifier, JsonValue, NonEmpty, SchemaModel
from .enums import SourcePolicy

SecretHandle = Annotated[str, StringConstraints(pattern=r"^(?:secret|vault|h6):[A-Za-z0-9_./-]{1,200}$")]


class ParamRef(SchemaModel):
    type: Literal["param"] = "param"
    name: NonEmpty


class GoalRef(SchemaModel):
    type: Literal["goal"] = "goal"
    key: NonEmpty


class VarRef(SchemaModel):
    """``var`` and a path into it: ``r1[0].price`` is ``r1`` + ``(0, "price")``."""

    type: Literal["var"] = "var"
    name: Identifier
    path: tuple[int | str, ...] = ()


class SecretRef(SchemaModel):
    """A vault handle; only the executor resolves it, at the field (§16.3)."""

    type: Literal["secret"] = "secret"
    handle: SecretHandle


class LiteralValue(SchemaModel):
    """A value written into a plan; ``policy`` records the source the check found."""

    type: Literal["literal"] = "literal"
    value: JsonValue
    policy: SourcePolicy | None = None


ValueRef = Annotated[ParamRef | GoalRef | VarRef | SecretRef, Field(discriminator="type")]
ArgValue = Annotated[ParamRef | GoalRef | VarRef | SecretRef | LiteralValue, Field(discriminator="type")]
