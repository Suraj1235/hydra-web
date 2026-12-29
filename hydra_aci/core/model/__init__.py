"""The plugged model: the four calls, their prompts, providers and accounting (§13.4, §20).

Why its own package: the model is the only outside dependency, and everything it
sees and returns is decided here.
"""

from .accounting import MeteredExtractor, MeteredModel, UsageMeter
from .extractor import QuarantinedExtractor
from .prompts import CallKind, Prompt, choose_prompt, plan_prompt, repair_prompt, write_prompt
from .providers import (AnthropicProvider, BaseProvider, Completion, ModelError, ModelOutputError, ModelRejected,
                        ModelUnavailable, OpenAICompatibleProvider, PersonChoice)
from .scripted import ScriptedProvider
from .tiered import TieredModel
from .transport import (MODEL_REQUEST_FIELDS, EgressTransport, HttpReply, HttpxTransport, Transport, TransportError,
                        TransportRefused)

__all__ = ["MODEL_REQUEST_FIELDS", "AnthropicProvider", "BaseProvider", "CallKind", "Completion", "EgressTransport", "HttpReply",
           "HttpxTransport", "MeteredExtractor", "MeteredModel", "ModelError", "ModelOutputError", "ModelRejected",
           "ModelUnavailable", "OpenAICompatibleProvider", "PersonChoice", "Prompt", "QuarantinedExtractor",
           "ScriptedProvider", "TieredModel", "Transport", "TransportError", "TransportRefused", "UsageMeter",
           "choose_prompt", "plan_prompt", "repair_prompt", "write_prompt"]
