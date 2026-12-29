"""Hydra schema 3.0.0: every type of design §11 and the shared rules over them.

Import from here (``from hydra_aci.core.schema import Capability``). Constants
live in :mod:`.constants`. This package is frozen after wave 0: build adapters
beside it and report the change you need instead of editing it.

Ours, because the document names but never defines them: conditions, predicates,
validation and drift records, provenance, redaction, cost, pagination, encodings,
value refs, budgets, plan programs, pause, caller and grant records, run-result
members, dossier members, server pins and the task record.

Ours, added where the document's structs cannot hold what its text requires:
``Capability.alternate_bindings`` (§11.3.1's second L3 binding), ``derived``
template values and GraphQL ``headers``, ``Expectation.element_gone``,
``TaskNode.loop``, ``RunResult.causes``, ``Provenance.origins`` (origin lock),
``ArgSource.original`` and the dossier's obstruction, error and re-entry maps.

Ours, where the document is silent or contradicts itself: ``binding`` is optional
until a command is validated; merging compares keys without their side-effect
class; hosts on two domains join only when each declares the other; a read
element that no longer resolves is broken drift; the run-status precedence is
in :func:`compute_status`.
"""

from __future__ import annotations

from . import constants
from .base import (SCHEMA_VERSION, FrozenDict, JsonValue, SchemaModel, Timestamp, canonical_json, freeze_json,
                   json_shape, jsonable, thaw_json)
from .bindings import (ArgMap, Binding, BodyTemplate, CapabilityCall, ComponentBinding, DerivedValue, Edge, GraphQlBinding,
                       HttpBinding, HumanStep, Layout, McpBinding, PageBinding, Pagination, StaticBinding,
                       UcpBinding, VariantKey, WebMcpBinding, WorkflowBinding, FormBinding)
from .callers import PERSON, Caller, CallerBudget, Grant, ReadKind, SiteGrant
from .capability import (Alias, AlternateBinding, BodyPath, Capability, ChangeEntry, CostEstimate, ElementRef,
                         Encoding, FieldClass, FieldRef, GuidedStep, LangPolicy, LayoutBinding, McpArg,
                         OutputSchema, Param, PausePoint, Provenance, QueryParam, RedactionRules, Scale,
                         TokenPos, UrlToken)
from .drift import (DriftAssessment, DriftFingerprint, DriftLevel, ElementFingerprint, ElementReading,
                    RequestFingerprint, SideEffectLabel, assess_drift, element_drift, element_score,
                    meets_binding_threshold, shape_drift)
from .elements import (Condition, ConditionKind, CountChange, ElementDescriptor, Expectation, PredicateOp,
                       ShapePredicate, ValuePredicate, element_fingerprint)
from .enums import (AuthRequirement, Availability, ComponentKind, ComponentOp, DisclosureClass, FailureClass,
                    FormFactor, FreshnessClass, IdentityMode, Kind, Loop, Method, NodeStatus, OperationVerb,
                    PageState, PauseKind, PauseReason, Route, Rung, RunStatus, SideEffect, Source, SourcePolicy,
                    Strength, Transport, Trust, Verb, Verdict, WallKind, stricter)
from .errors import (BudgetExhaustedError, ExpiredPause, GrantRefused, HydraError, IllTypedArgument,
                     RevokedServer, UnknownCapability)
from .evidence import ActionSummary, ArgSource, CheckOutcome, Evidence, Observation, SourceRef, Span
from .identity import (SiteDeclaration, alias_map, normalize_origin, origin_of, registrable_domain, site_key,
                       site_names)
from .json_schema import UnsafeSchema, check_json_schema, schema_errors
from .kernel import (TRANSITIONS, AccountLease, AccountRef, ContextState, IllegalTransition, KernelUnit,
                     LeaseState, TaskRecord, TaskState, next_state)
from .keys import (TOOL_NAME_PATTERN, OperationClass, OperationKey, capability_id, command_name, flag_name,
                   input_signature, plural, tool_name)
from .lifecycle import (ALLOWED_USES, DescriptorState, OfferLevel, Outcome, Use, ValidationKind, ValidationRecord,
                        ValidationRun, next_health, satisfies_validation)
from .merge import MergeOutcome, merge, narrower_schema, note_result_disagreement
from .migrate import MigrationError, MigrationResult, migrate, migrate_descriptor
from .paths import BadPath, field_paths, json_path_values, parse_json_path, template_placeholders, url_matches
from .pause import (Approval, CardLine, CommitDecision, Decision, Intent, Limit, PauseAnswer, PauseCard,
                    PauseRecord, PauseState, Resolution, commit_decision)
from .plan import (AnswerTemplate, Budget, CallOp, DoneOp, ForEachOp, HumanOp, IfOp, ObserveKind, ObserveOp,
                   PauseOp, PlanOp, PlanProgram, Predicate, SubOp, TaskNode, Usage, call_bound, template_refs)
from .records import (FAILURE_LADDER_BOUNDS, Checkpoint, Constraint, ConstraintLedger, EffectEntry, EffectState,
                      FailureRecord, SiteSession, failure_attempts_left, unreconciled)
from .refs import ArgValue, GoalRef, LiteralValue, ParamRef, SecretRef, ValueRef, VarRef
from .run import (Answer, ArtifactRef, CauseKind, Claim, Cost, NodeOutcome, NodeSummary, RunFacts, RunResult,
                  StatusCause, StatusReport, TaskTreeSummary, WallRecord, WriteOutcome, WriteState,
                  compute_status)
from .servers import AdmittedServer, server_id, tool_pin
from .secrets import (REDACTED, SecretFinding, SecretValueError, find_personal_values, find_secrets,
                      is_credential_name, redact, redact_text, refuse_secrets)
from .site import (AccessRecord, Bundle, BundleRefused, ChangeCount, DocFinding, Dossier, DriftCheck,
                   EndpointFinding, ErrorMapping, FlowNote, InterfaceRecord, Obstruction, RateObservation,
                   ReentryRoute, SitePreference, SiteProfile, WallObservation, imported, load_bundle)
from .values import (FRESHNESS_WINDOWS_S, FreshnessStatus, GoalValue, TimedValue, TypedValue, Validator,
                     freshness_window, verified_as_of)
from .vocabulary import (CANONICAL_NAMES, ENTITIES, VOCABULARY_VERSION, canonical_entity, canonical_name,
                         disclosure_class, entity_name, normalize_label)

__all__ = [
    "AdmittedServer", "DerivedValue", "server_id", "tool_pin",
    "ALLOWED_USES", "AccessRecord", "AccountLease", "AccountRef", "ActionSummary", "Alias",
    "AlternateBinding", "Answer", "AnswerTemplate", "Approval", "ArgMap", "ArgSource", "ArgValue",
    "ArtifactRef", "AuthRequirement", "Availability", "BadPath", "Binding", "BodyPath", "BodyTemplate",
    "Budget", "BudgetExhaustedError", "Bundle", "BundleRefused", "CANONICAL_NAMES", "CallOp", "Caller",
    "CallerBudget", "Capability", "CapabilityCall", "CardLine", "CauseKind", "ChangeCount", "ChangeEntry",
    "CheckOutcome", "Checkpoint", "Claim", "CommitDecision", "ComponentBinding", "ComponentKind",
    "ComponentOp", "Condition", "ConditionKind", "Constraint", "ConstraintLedger", "ContextState", "Cost",
    "CostEstimate", "CountChange", "Decision", "DescriptorState", "DisclosureClass", "DocFinding", "DoneOp",
    "Dossier", "DriftAssessment", "DriftCheck", "DriftFingerprint", "DriftLevel", "ENTITIES", "Edge",
    "EffectEntry", "EffectState", "ElementDescriptor", "ElementFingerprint", "ElementReading", "ElementRef",
    "Encoding", "EndpointFinding", "ErrorMapping", "Evidence", "Expectation", "ExpiredPause",
    "FAILURE_LADDER_BOUNDS", "FRESHNESS_WINDOWS_S", "FailureClass", "FailureRecord", "FieldClass",
    "FieldRef", "FlowNote", "ForEachOp", "FormFactor", "FreshnessClass", "FreshnessStatus", "FrozenDict",
    "FormBinding", "GoalRef", "GoalValue", "Grant", "GrantRefused", "GraphQlBinding", "GuidedStep", "HttpBinding",
    "HumanOp", "HumanStep", "HydraError", "IdentityMode", "IfOp", "IllTypedArgument", "IllegalTransition",
    "Intent", "InterfaceRecord", "JsonValue", "KernelUnit", "Kind", "LangPolicy", "Layout", "LayoutBinding",
    "LeaseState", "Limit", "LiteralValue", "Loop", "McpArg", "McpBinding", "MergeOutcome", "Method",
    "MigrationError", "MigrationResult", "NodeOutcome", "NodeStatus", "NodeSummary", "Observation",
    "ObserveKind", "ObserveOp", "Obstruction", "OfferLevel", "OperationClass", "OperationKey",
    "OperationVerb", "Outcome", "OutputSchema", "PERSON", "PageBinding", "PageState", "Pagination", "Param",
    "ParamRef", "PauseAnswer", "PauseCard", "PauseKind", "PauseOp", "PausePoint", "PauseReason",
    "PauseRecord", "PauseState", "PlanOp", "PlanProgram", "Predicate", "PredicateOp", "Provenance",
    "QueryParam", "REDACTED", "RateObservation", "ReadKind", "RedactionRules", "ReentryRoute",
    "RequestFingerprint", "Resolution", "RevokedServer", "Route", "RunFacts", "RunResult", "RunStatus",
    "Rung", "SCHEMA_VERSION", "Scale", "SchemaModel", "SecretFinding", "SecretRef", "SecretValueError",
    "ShapePredicate", "SideEffect", "SideEffectLabel", "SiteDeclaration", "SiteGrant", "SitePreference",
    "SiteProfile", "SiteSession", "Source", "SourcePolicy", "SourceRef", "Span", "StaticBinding",
    "StatusCause", "StatusReport", "Strength", "SubOp", "TOOL_NAME_PATTERN", "TRANSITIONS", "TaskNode",
    "TaskRecord", "TaskState", "TaskTreeSummary", "TimedValue", "Timestamp", "TokenPos", "Transport",
    "Trust", "TypedValue", "UcpBinding", "UnknownCapability", "UnsafeSchema", "UrlToken", "Usage", "Use",
    "VOCABULARY_VERSION", "ValidationKind", "ValidationRecord", "ValidationRun", "Validator",
    "ValuePredicate", "ValueRef", "VarRef", "VariantKey", "Verb", "Verdict", "WallKind", "WallObservation",
    "WallRecord", "WebMcpBinding", "WorkflowBinding", "WriteOutcome", "WriteState", "alias_map",
    "assess_drift", "call_bound", "canonical_entity", "canonical_json", "canonical_name", "capability_id",
    "check_json_schema", "command_name", "commit_decision", "compute_status", "constants",
    "disclosure_class", "element_drift", "element_fingerprint", "element_score", "entity_name",
    "failure_attempts_left", "field_paths", "find_personal_values", "find_secrets", "flag_name",
    "freeze_json", "freshness_window", "imported", "input_signature", "is_credential_name",
    "json_path_values", "json_shape", "jsonable", "load_bundle", "meets_binding_threshold", "merge",
    "migrate", "migrate_descriptor", "narrower_schema", "next_health", "next_state", "normalize_label",
    "normalize_origin", "note_result_disagreement", "origin_of", "parse_json_path", "plural", "redact",
    "redact_text", "refuse_secrets", "registrable_domain", "satisfies_validation", "schema_errors",
    "shape_drift", "site_key", "site_names", "stricter", "template_placeholders", "template_refs", "thaw_json",
    "tool_name", "unreconciled", "url_matches", "verified_as_of",
]
