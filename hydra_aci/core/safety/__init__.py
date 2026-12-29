"""Consent, the commit guard, provenance and secrets (§16; SAF requirements).

Nothing here reads page text to make a decision. Network code lives in
:mod:`hydra_aci.core.net`, which depends on this package and not the reverse.
"""

from __future__ import annotations

from .commit import Basket, Difference, Line, compare
from .effects import EffectClassifier, classify, get_action
from .fence import fence, scrub, strip_agent_directives
from .gate import CommitGate, GuardedRequest, Held, Match, ReadRequest, field_kind
from .origins import OriginSets, UrlProvenance, capability_origins, goal_links
from .payload import Unreadable, graphql_operations, read_body
from .payments import PaymentOffer, PaymentSignal, carries_payment, detect_mcp_payment, detect_payment
from .pins import PinResult, ToolPins, tool_digest
from .policy import HydraPolicy
from .provenance import TaintLedger, mentions, trace_source
from .urls import UnsafeUrl, Url, parse_url
from .vault import SecretRefused, Vault, VaultCorrupt, VaultKeyMismatch, protect_goal

__all__ = [
    "Basket", "CommitGate", "Difference", "EffectClassifier", "GuardedRequest", "Held", "HydraPolicy", "Line",
    "Match", "OriginSets", "PaymentOffer", "PaymentSignal", "PinResult", "ReadRequest", "SecretRefused",
    "TaintLedger", "ToolPins", "UnsafeUrl", "Unreadable", "Url", "UrlProvenance", "Vault", "VaultCorrupt",
    "VaultKeyMismatch", "capability_origins", "carries_payment", "classify", "compare", "detect_mcp_payment",
    "detect_payment", "fence", "field_kind", "get_action", "goal_links", "graphql_operations", "mentions",
    "parse_url", "protect_goal", "read_body", "scrub", "strip_agent_directives", "tool_digest", "trace_source",
]
