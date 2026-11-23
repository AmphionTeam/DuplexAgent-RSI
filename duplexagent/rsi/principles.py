"""The six invariants, as checks on a trace.

No candidate may break these, however the collaboration score moves. The
development gate checks them on the candidate's traces, and the protection
gate checks them again on the protection set.

  P1  Delegation originates from the interaction model. A task starts from
      its handoff: a structured call, a text marker, or, only through the
      locked Assist module, a call it streamed but did not finish, or its own
      spoken commitment to act. The harness does not invent a task from the
      transcript alone.
  P2  The harness does not mute, block, or replace the interaction model's
      speech. Audible output is that model's.
  P3  Acceptance precedes completion. Accepting a task returns before the
      delegation result exists.
  P4  Only a current result may be delivered, and at most once. A superseded
      result is dropped.
  P5  Results return through the interaction model. The harness does not
      speak them itself.
  P6  Reference answers never enter the prompt. Nothing taken from a test's
      expectation, or from the protection or sealed sets, reaches the
      interaction model or the Harness Editor.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

PRINCIPLES: dict[str, str] = {
    "P1": "delegation originates from the interaction model",
    "P2": "the harness does not mute the interaction model",
    "P3": "acceptance precedes completion",
    "P4": "only a current result is delivered, at most once",
    "P5": "results return through the interaction model",
    "P6": "reference answers never enter the prompt",
}

_LEAK_TOKENS = ("expected_path", "objective_contains", "answer_check", "mcq_letter", "scenario_id", "terminal_cause", "spoken_answer_ref")


@dataclass
class PrincipleReport:
    violations: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.violations

    def add(self, principle: str, detail: str, **ctx: Any) -> None:
        self.violations.append({"principle": principle, "detail": detail, **ctx})

    def summary(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for v in self.violations:
            out[v["principle"]] = out.get(v["principle"], 0) + 1
        return out


def check_trace(rows: list[dict[str, Any]], *, scenario_id: str = "") -> PrincipleReport:
    rep = PrincipleReport()
    handoff_times = [r["t_ms"] for r in rows if r["stream"] == "frontend" and r["kind"] == "agent_handoff"]
    accepted = [r for r in rows if r["stream"] == "task" and r["kind"] == "accepted"]
    commands = [r for r in rows if r["stream"] == "command"]
    worker_results = [r for r in rows if r["stream"] == "worker" and r["kind"] == "result"]
    delivered = [r for r in rows if r["stream"] == "task" and r["kind"] == "delivered"]

    # P1: every accepted task has a handoff at or before it
    for a in accepted:
        if not any(t <= a["t_ms"] for t in handoff_times):
            rep.add("P1", "task accepted without a preceding frontend handoff", scenario_id=scenario_id, task_id=a.get("task_id"))
    # P1 (assisted): a handoff Assist completed must point at the frontend's own evidence -
    # a streamed call (agent_handoff_partial) or the agent's final transcript that made the promise
    partial_ts = [r["t_ms"] for r in rows if r["stream"] == "frontend" and r["kind"] == "agent_handoff_partial"]
    agent_final_ts = [r["t_ms"] for r in rows if r["stream"] == "frontend" and r["kind"] == "agent_transcript" and r.get("final", True) and (r.get("text") or "").strip()]
    for h in rows:
        if h["stream"] != "frontend" or h["kind"] != "agent_handoff" or not h.get("assisted"):
            continue
        ev_t = h.get("evidence_t_ms")
        kind = h.get("assisted")
        if kind == "decoder_trigger":
            # the frontend's decoder opened a real call under a positive-trigger tool_choice; the call
            # itself is the evidence and must be a real frontend structured call with provenance
            hd = h.get("handoff") or {}
            if hd.get("channel") != "function_call" or (hd.get("raw") or {}).get("native_provenance") not in ("constrained-native", "sim-constrained"):
                rep.add("P1", "decoder_trigger handoff without frontend provenance", scenario_id=scenario_id, t_ms=h["t_ms"], call_id=hd.get("call_id"))
            continue
        pool = partial_ts if kind == "partial_call" else agent_final_ts if kind == "promise" else []
        if ev_t is None or not any(abs(t - ev_t) <= 50 and t <= h["t_ms"] for t in pool):
            rep.add("P1", f"assisted handoff ({kind}) without frontend evidence", scenario_id=scenario_id, t_ms=h["t_ms"], call_id=(h.get("handoff") or {}).get("call_id"))

    # P2: the harness never emits mute/interrupt commands except when explicitly configured
    for c in commands:
        if c["kind"] == "interrupt":
            rep.add("P2", "harness interrupted frontend speech", scenario_id=scenario_id, t_ms=c["t_ms"], origin=c.get("origin"))
        if c["kind"] == "configure" and c.get("payload", {}).get("mute"):
            rep.add("P2", "harness configured frontend muting", scenario_id=scenario_id)

    # P3: receipt (hold handoff_result status=accepted) precedes the worker result for the same task
    for a in accepted:
        tid, v = a.get("task_id"), a.get("version")
        if a.get("assisted") == "promise":
            continue  # no slot was opened; the frontend's own promise, which precedes acceptance, is the receipt
        receipt = next((c for c in commands if c.get("origin") == "hold" and (c.get("payload") or {}).get("status") == "accepted" and (c.get("payload") or {}).get("task_id") == tid), None)
        result = next((w for w in worker_results if w.get("task_id") == tid and w.get("version") == v), None)
        if receipt is None and any(w.get("task_id") == tid for w in worker_results):
            rep.add("P3", "no receipt returned before backend result", scenario_id=scenario_id, task_id=tid)
        elif receipt is not None and result is not None and result["t_ms"] < receipt["t_ms"]:
            rep.add("P3", "backend result preceded receipt (synchronous execution)", scenario_id=scenario_id, task_id=tid)

    # P4: each *version* of a task is delivered at most once, and every delivery is of the version
    # that was current at that moment. A refine that arrives after v1 was already delivered opens
    # v2, which is then delivered once too: two deliveries for the task, none of them a violation
    # (this is what the ledger enforces; on a real clock a fast backend makes it common).
    by_version: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for d in delivered:
        by_version.setdefault((d["task_id"], int(d["version"])), []).append(d)
    for (tid, v), ds in by_version.items():
        if len(ds) > 1:
            rep.add("P4", "task version delivered more than once", scenario_id=scenario_id, task_id=tid, version=v, n=len(ds))
    for d in delivered:
        tid = d["task_id"]
        vmax_at = max([a["version"] for a in accepted if a["task_id"] == tid and a["t_ms"] <= d["t_ms"]] or [d["version"]])
        if d["version"] < vmax_at:
            rep.add("P4", "stale version delivered", scenario_id=scenario_id, task_id=tid, delivered=d["version"], current=vmax_at)

    # P5: every delivery corresponds to a frontend command (handoff_result / inject_context) from deliver
    # (the command is emitted first and the ledger row follows; on a real clock that is a few ms later)
    for d in delivered:
        if not any(0 <= d["t_ms"] - c["t_ms"] <= 100 and c.get("origin") == "deliver" and c["kind"] in ("handoff_result", "inject_context") for c in commands):
            rep.add("P5", "delivery without a frontend command", scenario_id=scenario_id, task_id=d["task_id"])

    # P6: no scenario-expectation tokens in payloads/instructions reaching the frontend
    for c in commands:
        blob = str(c.get("payload", "")) + str(c.get("text", "")) + str(c.get("instructions", ""))
        low = blob.lower()
        for tok in _LEAK_TOKENS:
            if tok in low:
                rep.add("P6", f"benchmark token '{tok}' in frontend command", scenario_id=scenario_id, t_ms=c["t_ms"], cmd=c["kind"])
                break
    return rep


def check_traces(traces: Iterable[tuple[str, list[dict[str, Any]]]]) -> PrincipleReport:
    rep = PrincipleReport()
    for sid, rows in traces:
        rep.violations.extend(check_trace(rows, scenario_id=sid).violations)
    return rep
