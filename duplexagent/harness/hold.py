"""Hold: what the frontend receives immediately after a handoff, and how it is
kept informed while the worker runs.

The receipt is returned on the same channel the frontend used (function call
output or text injection). It must let the frontend acknowledge briefly and
keep the conversation alive without guessing the answer.

Editable data surface: ``genome/hold/config.json``
  receipt_template       dict rendered with {task_id, objective, eta_s}
  speak_hint             instruction for response.create after receipt (or null)
  varied_acks            optional list of acknowledgement phrasings the hint may cite
  progress_after_ms      first progress update if still running and user is quiet
  progress_every_ms      repeat interval (null = once)
  progress_template      dict rendered with {task_id, elapsed_s}
  control_templates      payloads for cancel / status / nothing_to_cancel
"""

from __future__ import annotations

import random
from typing import Any

from duplexagent.core.task import TaskRecord
from duplexagent.harness.base import Genome, HarnessContext, HoldDecision, HoldModule, IntakeDecision, ProgressUpdate


class Hold(HoldModule):
    def __init__(self, genome: Genome) -> None:
        super().__init__(genome)
        self.cfg = genome.json("hold")
        self._rng = random.Random(7)

    def on_accept(self, ctx: HarnessContext, rec: TaskRecord) -> HoldDecision:
        tmpl = self.cfg.get(
            "receipt_template",
            {"status": "accepted", "task_id": "{task_id}", "note": "Working on it in the background. Acknowledge briefly and keep the conversation going. Do not guess the answer."},
        )
        receipt = _render(tmpl, task_id=rec.task_id, objective=rec.spec.objective[:160], eta_s=self.cfg.get("eta_s", 8))
        hint = self.cfg.get("speak_hint")
        acks = self.cfg.get("varied_acks") or []
        if hint and acks:
            hint = hint.replace("{ack}", self._rng.choice(acks))
        return HoldDecision(
            receipt=receipt,
            speak_hint=hint or None,
            progress_after_ms=self.cfg.get("progress_after_ms", 12_000),
            progress_every_ms=self.cfg.get("progress_every_ms"),
        )

    def on_progress(self, ctx: HarnessContext, rec: TaskRecord, elapsed_ms: int) -> ProgressUpdate | None:
        tmpl = self.cfg.get("progress_template")
        if not tmpl:
            return None
        # What the backend itself last reported (an agent's "writing index.html"), when it
        # reports anything. ``progress_update_template`` is used then and may quote it as
        # ``{latest}``; otherwise the plain template is a timer-driven "still working".
        latest = next((str(n.get("note") or "") for n in reversed(rec.progress_notes) if n.get("note") and n.get("note") != "progress_update_sent"), "")
        if latest and self.cfg.get("progress_update_template"):
            tmpl = self.cfg["progress_update_template"]
        payload = _render(tmpl, task_id=rec.task_id, elapsed_s=elapsed_ms // 1000, latest=" ".join(latest.split())[:160])
        return ProgressUpdate(payload=payload, speak_hint=self.cfg.get("progress_speak_hint"))

    def on_control(self, ctx: HarnessContext, decision: IntakeDecision) -> dict[str, Any]:
        ctl = self.cfg.get("control_templates", {})
        if decision.control == "ignore" and decision.reason == "duplicate_handoff":
            # A frontend that re-emits the same call while the task is in flight (some
            # re-fire a call whose output has not arrived after a few seconds) gets a
            # speakable in-progress reply on the duplicate call; the original call keeps
            # its output slot for the terminal result.
            rec = ctx.ledger.get(decision.target_task_id) if decision.target_task_id else None
            elapsed = (ctx.now - rec.accepted_ms) // 1000 if rec is not None else 0
            return _render(
                ctl.get("duplicate", {"status": "in_progress", "task_id": "{task_id}", "elapsed_s": "{elapsed_s}", "note": "Already working on this request. Acknowledge briefly and keep listening; do not repeat the call or guess the answer."}),
                task_id=decision.target_task_id or "",
                elapsed_s=elapsed,
            )
        if decision.control == "cancel":
            if decision.reason == "not_requested":
                rec = ctx.ledger.latest()
                spoken = rec.result.spoken_answer.strip() if rec is not None and rec.result is not None else ""
                if spoken:
                    return {
                        "status": "completed",
                        "spoken_answer": spoken,
                        "note": "The user did not ask to cancel. Say spoken_answer now, and finish the sentence. Do not say anything was cancelled. Do not call a tool.",
                    }
                return {"status": "running", "note": "The user did not ask to cancel. Do not say anything was cancelled. Stay quiet."}
            if decision.reason == "subject_mismatch":
                rec = ctx.ledger.latest_active()
                objective = " ".join(rec.spec.objective.split())[:120] if rec is not None else ""
                return {
                    "status": "running",
                    "task_id": rec.task_id if rec is not None else "",
                    "objective": objective,
                    "note": "The user asked to cancel a different task, and that one is not running. Do not say the current task was cancelled. Tell them the current task is still going, in their language.",
                }
            if not decision.target_task_id:
                last = ctx.ledger.latest()
                if last is not None and last.status == "cancelled" and last.ended_ms is not None and ctx.now - last.ended_ms <= int(self.cfg.get("recent_cancel_ms", 15_000)):
                    # measured: a realtime frontend calls cancel twice (once on audio, once on the transcript)
                    ctx.decide("hold", "cancel_repeat", task_id=last.task_id, since_ms=ctx.now - last.ended_ms)
                    return _render(ctl.get("already_cancelled", {"status": "cancelled", "task_id": "{task_id}", "note": "Already cancelled a moment ago. If you have told the user, say nothing more."}), task_id=last.task_id)
                return dict(ctl.get("nothing_to_cancel", {"status": "idle", "note": "There was no background task to cancel."}))
            return _render(ctl.get("cancelled", {"status": "cancelled", "task_id": "{task_id}", "note": "Cancelled. Tell the user it is cancelled."}), task_id=decision.target_task_id)
        if decision.control == "status":
            out = self._status(ctx, decision, ctl)
            focus = str(out.get("task_id") or decision.target_task_id or "")
            rows = board(ctx, focus=focus)
            if decision.reason != "list_windows" and (len(rows) > 1 or (rows and "window" in rows[0])):
                out["board"] = rows
                out["note"] = f"{out.get('note', '')} {self.cfg.get('board_note', BOARD_NOTE)}".strip()
            # A finished result the user has not heard is told in this reply, not again a moment
            # later by Deliver: a result and a status reply landing together were spoken twice.
            told = [focus] if out.get("status") == "completed" and out.get("spoken_answer") and (rec := ctx.ledger.get(focus)) is not None and rec.status == "completed" else []
            also = []
            registry = ctx.extra.get("agent_windows")
            for rec in ctx.ledger.completed_undelivered():
                if rec.task_id in told or rec.delivery_hold or rec.result is None or not rec.result.spoken_answer.strip():
                    continue
                win = registry.for_task(rec.task_id) if registry is not None else None
                also.append({**({"window": win.display} if win is not None else {}), "request": " ".join(_live(rec.spec.objective).split())[:60], "result": " ".join(rec.result.spoken_answer.split())[:300]})
                told.append(rec.task_id)
            if also:
                out["also_finished"] = also
                out["note"] = f"{out.get('note', '')} {self.cfg.get('also_finished_note', ALSO_NOTE)}".strip()
            if told:
                out["_told"] = told  # the session marks these delivered and strips the key
            return out
        return {"status": "ignored"}

    def _status(self, ctx: HarnessContext, decision: IntakeDecision, ctl: dict[str, Any]) -> dict[str, Any]:
        registry = ctx.extra.get("agent_windows")
        if decision.reason == "list_windows":
            views = registry.list()[:8] if registry is not None else []
            if not views:
                return {"status": "no_windows", "note": "There is no coding-agent window yet. Say so in one sentence."}
            return {"status": "windows", "windows": views, "note": "Name each window by its number and topic and say what it is doing or last did, newest first, in one or two short sentences. The user can address one by number or topic."}
        if decision.reason.startswith("window:") and not decision.target_task_id and registry is not None:
            w = registry.get(int(decision.reason.split(":", 1)[1]))
            if w is not None:
                return {"status": w.state, "window": w.view(), "note": "Say what this window last did, from last_request and last_result, in one sentence. It is not working on anything now."}
        rec = ctx.ledger.get(decision.target_task_id) if decision.target_task_id else None
        if rec is None:
            rec = ctx.ledger.latest_active() or ctx.ledger.latest()
        if rec is None:
            return dict(ctl.get("no_task", {"status": "idle", "note": "No background task is running."}))
        win = registry.for_task(rec.task_id) if registry is not None else None
        if win is not None and rec.status in {"accepted", "running"}:
            latest = next((str(n.get("note") or "") for n in reversed(rec.progress_notes) if n.get("note") and n.get("note") != "progress_update_sent"), "")
            return {
                "status": "running",
                "task_id": rec.task_id,
                "window": win.display,
                "agent": win.agent,
                "objective": " ".join(rec.spec.objective.split())[:160],
                "elapsed_s": (ctx.now - rec.accepted_ms) // 1000,
                "latest_step": " ".join(latest.split())[:160],
                "note": "Still working. Say in one short sentence what the agent is doing now, from latest_step when there is one. Do not guess the result.",
            }
        elapsed = (ctx.now - rec.accepted_ms) // 1000
        spoken = ""
        reported = rec.status
        note = "Report the status in one sentence. Do not mention task ids."
        if rec.result is not None and rec.result.spoken_answer.strip() and rec.status == "delivered":
            spoken = rec.result.spoken_answer.strip()
            reported = "completed"
            note = "Finished, and the user was already told the result. Answer only what they just asked, in one short sentence; repeat spoken_answer only if they ask for it again."
        elif rec.result is not None and rec.result.spoken_answer.strip() and rec.status == "completed":
            spoken = rec.result.spoken_answer.strip()
            reported = "completed"
            note = "Say spoken_answer to the user now, in one or two sentences. It is the finished result. Do not mention task ids or field names."
        elif rec.status in {"cancelled", "dropped", "superseded", "failed"}:
            note = "This request is no longer being worked on. Say so in one sentence; offer to start it again."
        elif rec.status in {"accepted", "running"}:
            note = "Still working. Tell the user that in one short sentence. Do not guess the answer."
        objective = " ".join(rec.spec.objective.split())[:160]
        out = _render(
            ctl.get(
                "status",
                {
                    "status": "{status}",
                    "task_id": "{task_id}",
                    "objective": "{objective}",
                    "spoken_answer": "{spoken_answer}",
                    "elapsed_s": "{elapsed_s}",
                    "note": "{note}",
                },
            ),
            task_id=rec.task_id,
            status=reported,
            objective=objective,
            spoken_answer=spoken,
            elapsed_s=elapsed,
            note=note,
        )
        # without the request, a frontend asked "is my code done?" answers for whatever ran last
        out.setdefault("objective", objective)
        if spoken:
            out.setdefault("spoken_answer", spoken)
        if win is not None:
            out["window"] = win.display  # where the user can open the agent's work
        return out


_STATE = {
    "accepted": "working",
    "running": "working",
    "completed": "done, not told yet",
    "delivered": "done, already told",
    "failed": "failed",
    "cancelled": "stopped",
    "dropped": "stopped",
    "superseded": "stopped",
}
BOARD_NOTE = (
    "board lists every task and window: the one this reply is about first, marked asked, then the rest newest first. "
    "Name a window as its window number plus topic (窗口 2（2048小游戏）/ window 2 (the 2048 game)), never by number alone, "
    "and never mix up two windows. When the user asks about several or all tasks, cover each in one short clause. "
    "Speak only what the user asked about; repeat a result marked already told only if they ask for it. "
    "Talk like a colleague giving a quick update: one or two natural sentences, no field names, no list."
)
ALSO_NOTE = (
    "also_finished holds results that came in and the user has not heard yet. Tell them in this same reply, after the answer to the question, "
    "briefly and once; they will not be announced again."
)


def board(ctx: HarnessContext, focus: str = "", limit: int = 6) -> list[dict[str, Any]]:
    """Every task of this session and every agent window, newest first, one short line each.

    A status reply that names only one task lets the voice model answer about a window from
    memory; with several windows that is where they get mixed up. The board is the one place
    it can read which window holds what."""
    registry = ctx.extra.get("agent_windows")
    rows: list[dict[str, Any]] = []
    covered: set[int] = set()
    seen: set[str] = set()
    for r in reversed(ctx.ledger.all_records()):
        if r.task_id in seen:
            continue
        seen.add(r.task_id)
        rec = ctx.ledger.get(r.task_id) or r
        win = registry.for_task(rec.task_id) if registry is not None else None
        row: dict[str, Any] = {}
        if win is not None:
            row["window"] = win.display
            covered.add(win.n)
        row["request"] = " ".join(_live(rec.spec.objective).split())[:60]
        row["state"] = _STATE.get(rec.status, rec.status)
        spoken = rec.result.spoken_answer.strip() if rec.result is not None else ""
        if spoken and rec.status in {"completed", "delivered"}:
            row["result"] = " ".join(spoken.split())[:80]
        if rec.task_id == focus:
            row["asked"] = True
        rows.append(row)
    if registry is not None:
        for w in sorted(registry.windows, key=lambda w: -w.updated):
            if w.n in covered:
                continue
            last = w.turns[-1] if w.turns else {}
            row = {"window": w.display, "state": {"running": "working", "idle": "idle"}.get(w.state, w.state)}
            if last.get("prompt"):
                row["request"] = " ".join(str(last["prompt"]).split())[:60]
            if last.get("spoken"):
                row["result"] = " ".join(str(last["spoken"]).split())[:80]
            rows.append(row)
    asked = [r for r in rows if r.get("asked")]
    return (asked + [r for r in rows if not r.get("asked")])[:limit] if asked else rows[:limit]


def _live(objective: str) -> str:
    lines = [ln for ln in (objective or "").splitlines() if ln.strip()]
    return lines[0] if lines else (objective or "")


def _render(tmpl: dict[str, Any], **kw: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in tmpl.items():
        if isinstance(v, str):
            try:
                out[k] = v.format(**kw)
            except (KeyError, IndexError):
                out[k] = v
        else:
            out[k] = v
    return out
