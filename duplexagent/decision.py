"""Ungated decision calls for code outside the harness modules.

Harness modules do not use this file. They ask through ``ctx.decisions`` (see
``duplexagent.decisions``), which reads the question from the genome, gates the
answer, applies the declared fallback and writes the trace row.

What remains here is the one call the demo's avatar stage needs: a batch of
questions answered with their raw confidences, gated by the caller. It shares the
process-wide engine, so it uses the same endpoint and key as the harness, and a
failure here does not open the harness circuit breaker.
"""

from __future__ import annotations

import threading

from duplexagent.decisions.engine import DecisionEngine

_engine: DecisionEngine | None = None
_engine_lock = threading.Lock()
_fail = threading.local()


def default_engine() -> DecisionEngine:
    """The process-wide engine, built from the environment on first use."""
    global _engine
    with _engine_lock:
        if _engine is None:
            _engine = DecisionEngine.from_env()
        return _engine


def set_default_engine(engine: DecisionEngine | None) -> None:
    global _engine
    with _engine_lock:
        _engine = engine


def failure_reason() -> str:
    """Why the last ``ask`` on this thread returned nothing."""
    return str(getattr(_fail, "reason", "") or "")


def ask(state: str, questions: dict) -> dict | None:
    """Answers for one batch of questions, or None. The caller applies its own gates."""
    answers, reason = default_engine().raw(state, questions, trip=False)
    _fail.reason = reason
    return answers
