"""Task specification, worker result and the versioned task ledger.

The ledger is a *protected* component: it enforces the frozen collaboration
invariants (current-version commit, deliver-at-most-once, stale results are
dropped) regardless of what the editable modules decide.
"""

from __future__ import annotations

from typing import Any, Callable, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

TaskStatus = Literal[
    "accepted",  # intake produced a spec, worker not yet started
    "running",  # worker executing
    "completed",  # current-version result committed, awaiting delivery
    "delivered",  # frontend has been handed the result (terminal, success)
    "superseded",  # a newer version of the same task replaced this version
    "cancelled",  # user cancelled (terminal)
    "failed",  # worker error (terminal; may be delivered as an apology)
    "dropped",  # result arrived for a non-current version and was discarded
]

TERMINAL: frozenset[str] = frozenset({"delivered", "superseded", "cancelled", "failed", "dropped"})

TaskRelationKind = Literal["new", "refine", "replace", "cancel", "status"]


class TaskRelation(BaseModel):
    kind: TaskRelationKind = "new"
    target_task_id: str = ""  # for refine/replace/cancel/status
    rationale: str = ""  # intake's short justification (traceable)


class TaskSpec(BaseModel):
    """Normalized delegate envelope produced by Intake and consumed by Worker."""

    task_id: str = Field(default_factory=lambda: uuid4().hex[:12])
    version: int = 1
    objective: str
    kind: Literal["answer", "compute", "research", "action", "unknown"] = "unknown"
    relation: TaskRelation = Field(default_factory=TaskRelation)
    # provenance: the frontend signal that started it, and settled ASR
    raw_call: dict[str, Any] = Field(default_factory=dict)
    settled_asr: str = ""
    recent_turns: list[dict[str, str]] = Field(default_factory=list)
    prior_results: list[dict[str, Any]] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)  # answer_format, language, max_words
    repairs: list[str] = Field(default_factory=list)  # what intake had to fix
    created_ms: int = 0


class WorkerResult(BaseModel):
    task_id: str
    version: int
    status: Literal["ok", "error", "partial"] = "ok"
    spoken_answer: str = ""
    summary: str = ""
    reasoning: str = ""
    confidence: float | None = None
    sources: list[str] = Field(default_factory=list)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    error: str = ""
    latency_ms: int = 0
    raw: dict[str, Any] = Field(default_factory=dict)


class TaskRecord(BaseModel):
    spec: TaskSpec
    status: TaskStatus = "accepted"
    result: WorkerResult | None = None
    accepted_ms: int = 0
    started_ms: int | None = None
    completed_ms: int | None = None
    delivered_ms: int | None = None
    ended_ms: int | None = None
    history: list[dict[str, Any]] = Field(default_factory=list)
    progress_notes: list[dict[str, Any]] = Field(default_factory=list)
    # The user already corrected or cancelled this version. A result may still
    # commit, but it must not be spoken.
    delivery_hold: bool = False

    @property
    def task_id(self) -> str:
        return self.spec.task_id

    @property
    def version(self) -> int:
        return self.spec.version

    @property
    def active(self) -> bool:
        return self.status in {"accepted", "running", "completed"}


class LedgerError(RuntimeError):
    pass


class TaskLedger:
    """Versioned task lifecycle. Multiple concurrent tasks are allowed; each
    task_id has exactly one *current* version."""

    def __init__(self, *, max_concurrent: int = 3, on_transition: Callable[[dict[str, Any]], None] | None = None) -> None:
        self.max_concurrent = max_concurrent
        self.on_transition = on_transition
        self._records: dict[tuple[str, int], TaskRecord] = {}
        self._current_version: dict[str, int] = {}
        self._order: list[tuple[str, int]] = []
        self.transitions: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ #
    # queries
    # ------------------------------------------------------------------ #
    def get(self, task_id: str, version: int | None = None) -> TaskRecord | None:
        if version is None:
            version = self._current_version.get(task_id)
            if version is None:
                return None
        return self._records.get((task_id, version))

    def current(self, task_id: str) -> TaskRecord | None:
        return self.get(task_id)

    def active_tasks(self) -> list[TaskRecord]:
        out = []
        for tid, ver in self._current_version.items():
            rec = self._records[(tid, ver)]
            if rec.active:
                out.append(rec)
        return sorted(out, key=lambda r: r.accepted_ms)

    def latest_active(self) -> TaskRecord | None:
        act = self.active_tasks()
        return act[-1] if act else None

    def latest(self) -> TaskRecord | None:
        """Current version of the most recently accepted task, including finished ones."""
        seen: set[str] = set()
        for tid, _ver in reversed(self._order):
            if tid in seen:
                continue
            seen.add(tid)
            rec = self.get(tid)
            if rec is not None:
                return rec
        return None

    @property
    def revision(self) -> int:
        """Grows by one on every transition. A reader that saw revision ``n`` and still sees
        ``n`` after an await knows the ledger did not move in between."""
        return len(self.transitions)

    def all_records(self) -> list[TaskRecord]:
        return [self._records[k] for k in self._order]

    def completed_undelivered(self) -> list[TaskRecord]:
        return [r for r in self.active_tasks() if r.status == "completed"]

    # ------------------------------------------------------------------ #
    # transitions (all traced)
    # ------------------------------------------------------------------ #
    def _transition(self, rec: TaskRecord, new: TaskStatus, t_ms: int, **info: Any) -> None:
        old = rec.status
        rec.status = new
        if new in TERMINAL:
            rec.ended_ms = t_ms
        row = {"t_ms": t_ms, "task_id": rec.task_id, "version": rec.version, "from": old, "to": new, **info}
        rec.history.append(row)
        self.transitions.append(row)
        if self.on_transition is not None:
            self.on_transition(row)

    def accept(self, spec: TaskSpec, t_ms: int) -> TaskRecord:
        """Register a new task or a new version of an existing task."""
        rel = spec.relation
        if rel.kind == "refine" and rel.target_task_id and rel.target_task_id in self._current_version:
            prev = self.get(rel.target_task_id)
            assert prev is not None
            spec.task_id = prev.task_id
            spec.version = prev.version + 1
            if prev.active:
                self._transition(prev, "superseded", t_ms, by_version=spec.version)
        elif rel.kind == "replace" and rel.target_task_id and rel.target_task_id in self._current_version:
            prev = self.get(rel.target_task_id)
            assert prev is not None
            if prev.active:
                self._transition(prev, "cancelled", t_ms, reason="replaced", by_task=spec.task_id)
        elif len(self.active_tasks()) >= self.max_concurrent:
            # protected fairness rule: oldest active task is superseded
            oldest = self.active_tasks()[0]
            self._transition(oldest, "superseded", t_ms, reason="max_concurrent", by_task=spec.task_id)
        spec.created_ms = t_ms
        rec = TaskRecord(spec=spec, accepted_ms=t_ms)
        key = (spec.task_id, spec.version)
        self._records[key] = rec
        self._current_version[spec.task_id] = spec.version
        self._order.append(key)
        self._transition(rec, "accepted", t_ms, relation=rel.kind)
        return rec

    def start(self, task_id: str, version: int, t_ms: int) -> TaskRecord | None:
        rec = self._records.get((task_id, version))
        if rec is None or rec.status != "accepted":
            return None
        rec.started_ms = t_ms
        self._transition(rec, "running", t_ms)
        return rec

    def cancel(self, task_id: str, t_ms: int, reason: str = "user") -> TaskRecord | None:
        rec = self.get(task_id)
        if rec is None or not rec.active:
            return rec
        self._transition(rec, "cancelled", t_ms, reason=reason)
        return rec

    def commit(self, result: WorkerResult, t_ms: int) -> tuple[TaskRecord | None, str]:
        """Attach a worker result. Returns (record, verdict).

        verdict in {"committed", "failed", "stale_version", "not_active", "unknown"}.
        Only the *current* version of an active task may be committed.
        """
        rec = self._records.get((result.task_id, result.version))
        if rec is None:
            return None, "unknown"
        cur = self._current_version.get(result.task_id)
        if cur != result.version:
            rec.result = result
            if not rec.status in TERMINAL:
                self._transition(rec, "dropped", t_ms, reason="stale_version", current=cur)
            return rec, "stale_version"
        if rec.status not in {"running", "accepted"}:
            return rec, "not_active"
        rec.result = result
        rec.completed_ms = t_ms
        if result.status == "error":
            self._transition(rec, "failed", t_ms, error=result.error[:200])
            return rec, "failed"
        self._transition(rec, "completed", t_ms)
        return rec, "committed"

    def mark_delivered(self, task_id: str, version: int, t_ms: int) -> TaskRecord:
        rec = self._records.get((task_id, version))
        if rec is None:
            raise LedgerError(f"unknown task {task_id}v{version}")
        if rec.status == "delivered":
            raise LedgerError(f"task {task_id}v{version} already delivered")
        if rec.status != "completed":
            raise LedgerError(f"task {task_id}v{version} not completed (status={rec.status})")
        if self._current_version.get(task_id) != version:
            raise LedgerError(f"task {task_id}v{version} is not the current version")
        rec.delivered_ms = t_ms
        self._transition(rec, "delivered", t_ms)
        return rec

    def note_progress(self, task_id: str, version: int, t_ms: int, note: str) -> None:
        rec = self._records.get((task_id, version))
        if rec is not None:
            rec.progress_notes.append({"t_ms": t_ms, "note": note})

    def snapshot(self) -> dict[str, Any]:
        return {
            "active": [
                {"task_id": r.task_id, "version": r.version, "status": r.status, "objective": r.spec.objective}
                for r in self.active_tasks()
            ],
            "count": len(self._order),
        }
