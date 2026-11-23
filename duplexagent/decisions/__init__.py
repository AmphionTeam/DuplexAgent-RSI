"""Decisions: the small judgments harness modules delegate to a decision model (JEV).

See ``spec.py`` for the genome surface, ``transport.py`` for where a question is
answered, and ``engine.py`` for gating, caching, fallback and tracing.
"""

from duplexagent.decisions.engine import Decider, DecisionEngine, EngineStats, Verdict
from duplexagent.decisions.edit import apply_decision_edit
from duplexagent.decisions.spec import (
    CATALOG,
    SCHEMA,
    CatalogEntry,
    DecisionSpec,
    FallbackRule,
    SpecError,
    build_spec,
    load_specs,
    parse_decisions,
    validate_decisions_file,
)
from duplexagent.decisions.transport import (
    JevTransport,
    LexicalTransport,
    NullTransport,
    ReplayTransport,
    ScriptedTransport,
    Transport,
    TransportError,
    transport_from_env,
)

__all__ = [
    "CATALOG",
    "SCHEMA",
    "CatalogEntry",
    "Decider",
    "DecisionEngine",
    "DecisionSpec",
    "EngineStats",
    "FallbackRule",
    "JevTransport",
    "LexicalTransport",
    "NullTransport",
    "ReplayTransport",
    "ScriptedTransport",
    "SpecError",
    "Transport",
    "TransportError",
    "Verdict",
    "apply_decision_edit",
    "build_spec",
    "load_specs",
    "parse_decisions",
    "transport_from_env",
    "validate_decisions_file",
]
