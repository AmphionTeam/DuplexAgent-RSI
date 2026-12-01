"""Decision engine: one place every module judgment goes through.

``DecisionEngine``  transport + answer cache + circuit breaker. Shared by sessions.
``Decider``         the engine bound to one session: the genome's specs, the session
                    clock and the trace. Modules call ``ctx.decisions.ask(...)``.
``Verdict``         what came back, including an answer the gate threw away.

Every ask writes one ``jev`` trace row (kind ``decision``) carrying the module, the
decision id, the rendered state, the answer, the confidence, whether the gate kept it,
where the final value came from (``jev`` / ``cache`` / ``fallback`` / ``none``) and the
spec digest. A wrong outcome can be traced to the exact question and surface version
that produced it, which is what the RSI diagnoser and editor work from.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterator

from duplexagent.decisions.spec import CATALOG, DecisionSpec, build_spec
from duplexagent.decisions.transport import NullTransport, Transport, TransportError, transport_from_env

_DOWN_FOR_S = 8.0
_STRIKES = 2  # consecutive transport failures that mute the endpoint for _DOWN_FOR_S
_CACHE_MAX = 512
_STATE_IN_TRACE = 600
# expected offline or transient; not worth a warning
_QUIET_REASONS = {"muted", "no_key", "no_url", "TimeoutError"}
_HINTS = {
    "http_401": "Check the OpenRouter key (DUPLEXAGENT_DECISION_API_KEY, OPENROUTER_API_KEY or DUPLEXAGENT_KEY_FILE).",
    "http_402": "The OpenRouter account needs credit.",
    "http_403": "If the service says the model is not available in your region, set DUPLEXAGENT_PROXY.",
}
_log = logging.getLogger("duplexagent.decisions")


@dataclass
class Verdict:
    decision: str
    value: Any = None  # str (choice) | bool (noul) | None (no decision)
    confidence: float = 0.0
    source: str = "none"  # jev | cache | fallback | none
    reason: str = ""  # kept | below_gate | unknown | empty | disabled | timeout tag | rule:<i> | default | no_spec
    model_answer: str = ""  # what the model said, kept or not
    kept: bool = False  # the model's answer passed the gate
    latency_ms: float = 0.0
    state: str = ""
    digest: str = ""

    @property
    def decided(self) -> bool:
        return self.value is not None

    @property
    def by_model(self) -> bool:
        return self.source in {"jev", "cache"}

    def __bool__(self) -> bool:  # ``if verdict:`` reads as "was something decided"
        return self.value is not None


@dataclass
class EngineStats:
    asked: int = 0
    answered: int = 0
    cached: int = 0
    gated: int = 0
    failed: int = 0
    fallback: int = 0
    by_reason: dict[str, int] = field(default_factory=dict)


class DecisionEngine:
    def __init__(self, transport: Transport | None = None, *, cache: bool = True, down_for_s: float = _DOWN_FOR_S) -> None:
        self.transport: Transport = transport or NullTransport()
        self.cache_enabled = cache
        self.down_for_s = down_for_s
        self.stats = EngineStats()
        self._cache: dict[tuple[str, str, str], tuple[Any, float, str]] = {}
        self._down_until = 0.0
        self._strikes = 0
        self._warned: set[str] = set()
        self._lock = threading.Lock()
        # Set by a caller that owns time (the virtual-clock simulator): asks then run on the
        # caller's thread even when the transport is networked, so simulated time cannot move
        # while an answer is pending.
        self.inline = False

    @classmethod
    def from_env(cls, kind: str | None = None) -> "DecisionEngine":
        return cls(transport_from_env(kind))

    @property
    def blocking(self) -> bool:
        """True when an ask may wait on the network; the session then leaves the event loop for it."""
        return bool(getattr(self.transport, "blocking", False)) and not self.inline

    @property
    def name(self) -> str:
        return str(getattr(self.transport, "name", "unknown"))

    # ------------------------------------------------------------------ #
    def raw(self, state: str, questions: dict[str, Any], *, timeout_s: float | None = None, trip: bool = False) -> tuple[dict[str, Any] | None, str]:
        """Ungated batch for callers that apply their own gates (the demo's avatar cues).
        Returns ``(answers, failure_reason)``."""
        cleaned = " ".join((state or "").split())
        if not cleaned or not isinstance(questions, dict) or not questions:
            return None, "empty"
        try:
            return self._post(cleaned[:2000], questions, timeout_s=timeout_s, trip=trip), ""
        except TransportError as exc:
            return None, exc.reason

    def _post(self, state: str, questions: dict[str, Any], *, timeout_s: float | None, trip: bool = True) -> dict[str, Any]:
        if time.monotonic() < self._down_until:
            raise TransportError("muted")
        try:
            answers = self.transport.ask(state, questions, timeout_s=timeout_s)
        except TransportError as exc:
            if exc.reason not in _QUIET_REASONS and exc.reason not in self._warned:
                # every ask falls back silently, so a lasting failure (a region block, a bad
                # key) would otherwise only show up as worse behaviour
                self._warned.add(exc.reason)
                _log.warning("decision model %s unavailable (%s): %s. Decisions use the genome's fallback rules until it answers. %s", self.name, exc.reason, (exc.detail or "no detail").rstrip("."), _HINTS.get(exc.reason, ""))
            if exc.trip and trip:
                # one slow answer is not an outage: mute after two failures in a row
                self._strikes += 1
                if self._strikes >= _STRIKES:
                    self._down_until = time.monotonic() + self.down_for_s
                    self._strikes = 0
            raise
        self._strikes = 0
        return answers

    # ------------------------------------------------------------------ #
    def decide(self, spec: DecisionSpec, values: dict[str, Any], *, options: dict[str, str] | None = None) -> Verdict:
        """Ask one decision. Never raises: a failure is a verdict with ``value=None`` or a fallback."""
        state = spec.render_state(values)
        digest = spec.digest()
        v = Verdict(decision=spec.id, state=state, digest=digest)
        self.stats.asked += 1
        if not state:
            v.reason = "empty_state"
            return self._finish(spec, values, v)
        if not spec.enabled:
            v.reason = "disabled"
            return self._finish(spec, values, v)
        question = spec.question(options)
        if spec.type == "choice" and len(question.get("criteria") or {}) < 2:
            v.reason = "single_option"
            return self._finish(spec, values, v)
        key = (spec.id, state.lower(), digest + "|" + ",".join(sorted((options or {}).keys())))
        if self.cache_enabled:
            with self._lock:
                hit = self._cache.get(key)
            if hit is not None:
                v.value, v.confidence, v.model_answer = hit
                v.source, v.reason, v.kept = "cache", "kept", True
                self.stats.cached += 1
                return v
        t0 = time.perf_counter()
        try:
            answers = self._post(state, {spec.name: question}, timeout_s=(spec.timeout_ms / 1000.0) if spec.timeout_ms else None)
        except TransportError as exc:
            v.latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            v.reason = exc.reason
            self.stats.failed += 1
            return self._finish(spec, values, v)
        v.latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        ans = answers.get(spec.name) if isinstance(answers, dict) else None
        if not isinstance(ans, dict):
            v.reason = "no_answer"
            self.stats.failed += 1
            return self._finish(spec, values, v)
        if spec.type == "choice":
            choice = str(ans.get("choice") or "")
            conf = _float(ans.get("confidence"))
            v.model_answer, v.confidence = choice, conf
            allowed = question["criteria"]
            if not choice:
                v.reason = "empty"
            elif choice not in allowed:
                v.reason = "unknown"
            elif conf < spec.min_confidence:
                v.reason = "below_gate"
            else:
                v.value, v.kept, v.source, v.reason = choice, True, "jev", "kept"
        else:
            p = _float(ans.get("noul"), default=-1.0)
            v.confidence = max(p, 0.0)
            if p < 0.0:
                v.reason = "bad_payload"
            elif p >= 0.5 + spec.margin:
                v.value, v.kept, v.source, v.reason, v.model_answer = True, True, "jev", "kept", "yes"
            elif p <= 0.5 - spec.margin:
                v.value, v.kept, v.source, v.reason, v.model_answer = False, True, "jev", "kept", "no"
            else:
                v.reason, v.model_answer = "below_gate", "yes" if p >= 0.5 else "no"
        if v.kept:
            self.stats.answered += 1
            if self.cache_enabled:
                with self._lock:
                    if len(self._cache) >= _CACHE_MAX:
                        self._cache.pop(next(iter(self._cache)))
                    self._cache[key] = (v.value, v.confidence, v.model_answer)
            return v
        self.stats.gated += 1
        return self._finish(spec, values, v)

    def _finish(self, spec: DecisionSpec, values: dict[str, Any], v: Verdict) -> Verdict:
        """The model gave no usable answer: apply the spec's declared fallback."""
        self.stats.by_reason[v.reason] = self.stats.by_reason.get(v.reason, 0) + 1
        answer, why = spec.fallback(values)
        if answer is not None:
            v.value, v.source = answer, "fallback"
            v.reason = f"{v.reason}>{why}" if v.reason else why
            self.stats.fallback += 1
        return v


def _float(x: Any, default: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


TraceSink = Callable[..., Any]


# ids of the call / task being handled; set by ``Decider.scope`` (copied into worker threads)
_AMBIENT_REF: ContextVar[dict[str, Any]] = ContextVar("duplexagent_decision_ref", default={})


class Decider:
    """Session-bound view: resolves a decision name to the genome's spec, asks the engine and
    traces the verdict. ``specs`` come from ``<genome>/<module>/decisions.json``; a decision
    the genome does not declare uses the module's built-in ``default`` spec."""

    def __init__(self, engine: DecisionEngine | None, specs: dict[str, DecisionSpec] | None = None, *, sink: TraceSink | None = None, now_ms: Callable[[], int] | None = None) -> None:
        self.engine = engine or DecisionEngine()
        self.specs = dict(specs or {})
        self._sink = sink
        self._now = now_ms or (lambda: 0)
        self._aliases: dict[str, str] = {"intake.preempt": "intake.control"}
        self._merged: set[str] = set()

    @property
    def blocking(self) -> bool:
        return self.engine.blocking

    def spec(self, decision_id: str, default: dict[str, Any] | None = None) -> DecisionSpec | None:
        spec = self.specs.get(decision_id)
        if spec is None and decision_id in self._aliases:
            parent = self.specs.get(self._aliases[decision_id])
            if parent is not None:
                # the genome words one question for both sites; the site keeps its own fallback
                spec = replace(parent, id=decision_id, rules=(), default=None, fallback_declared=False)
                self.specs[decision_id] = spec
        if spec is None and default is not None:
            spec = build_spec(decision_id, default, strict=False)
            self.specs[decision_id] = spec
            self._merged.add(decision_id)
        elif spec is not None and not spec.fallback_declared and default is not None and decision_id not in self._merged:
            builtin = build_spec(decision_id, default, strict=False)
            spec = replace(spec, rules=builtin.rules, default=builtin.default)
            self.specs[decision_id] = spec
            self._merged.add(decision_id)
        return spec

    @contextmanager
    def scope(self, **ref: Any) -> Iterator[None]:
        """Ids of what is being handled (``call_id``, ``task_id``, ``trigger``). Every decision
        asked inside the block carries them on its trace row, so a verdict can be joined to the
        call or task it was asked for without the module passing ids around."""
        token = _AMBIENT_REF.set({**_AMBIENT_REF.get(), **{k: v for k, v in ref.items() if v not in (None, "")}})
        try:
            yield
        finally:
            _AMBIENT_REF.reset(token)

    def ask(self, decision_id: str, *, default: dict[str, Any] | None = None, options: dict[str, str] | None = None, ref: dict[str, Any] | None = None, **values: Any) -> Verdict:
        """Ask ``<module>.<name>`` with the fields the module supplies. ``ref`` adds ids
        (task, call) to the trace row. Returns a ``Verdict``; ``verdict.value`` is None when
        neither the model nor a declared fallback decided."""
        spec = self.spec(decision_id, default)
        if spec is None:
            v = Verdict(decision=decision_id, reason="no_spec")
        else:
            v = self.engine.decide(spec, values, options=options)
        self._trace(v, spec, options, ref)
        return v

    def _trace(self, v: Verdict, spec: DecisionSpec | None, options: dict[str, str] | None, ref: dict[str, Any] | None) -> None:
        if self._sink is None:
            return
        module, _, name = v.decision.partition(".")
        self._sink(
            self._now(),
            "jev",
            "decision",
            module=module,
            decision=v.decision,
            name=name,
            type=spec.type if spec else "",
            state=v.state[:_STATE_IN_TRACE],
            options=sorted({**(spec.criteria if spec else {}), **(options or {})}) if (spec is None or spec.type == "choice") else None,
            value=v.value,
            choice=v.model_answer,
            confidence=round(v.confidence, 3),
            kept=v.kept,
            source=v.source,
            reason=v.reason,
            latency_ms=v.latency_ms,
            transport=self.engine.name,
            digest=v.digest,
            in_catalog=v.decision in CATALOG,
            **{**_AMBIENT_REF.get(), **(ref or {})},
        )
