"""Conductor: the engine's orchestration decisions, as a genome module.

Until this module existed these decisions were hard-wired in ``core/session.py`` (protected):
after a receipt / progress / result the engine asked the frontend to speak if, and only if, the
issuing module supplied a ``speak_hint`` and the frontend accepts ``response.create``; a result
the frontend never voiced was simply lost. The defaults below are *exactly* that behaviour, so
a genome that does not declare the module (or ships an empty ``conductor/config.json``) runs as
before. The config gives the first knobs; the code surface (``code/conductor.py``, subclass of
this class) gives the whole hook set.

Editable data surface: ``genome/conductor/config.json``
  speak_after_receipt      true: request speech after the receipt even without a Hold speak_hint,
                           with ``receipt_instructions`` (default false = only on a speak_hint)
  receipt_instructions     the response.create instruction used then
  speak_after_delivery     same for results (``delivery_instructions``); on frontends whose result
                           channel is a context injection the adapter already requests the
                           narration (see Policy.session_params.result_response), so this is for
                           the function-output channel
  delivery_instructions
  delivery_watch_ms        null: no watch; else if the frontend has not started speaking this many
                           ms after a delivery, one nudge is sent
  nudge_instructions       the nudge (response.create instruction)
  failure_nudge_instructions  the nudge for a failed task (or one with an empty answer)
  nudge_channel            "request_response" (default) | "inject_context" (re-inject the result
                           text, or ``[TASK FAILED] <objective>``, with the nudge instruction as
                           the narration instruction)
  max_nudges_per_task      default 1
"""

from __future__ import annotations

from typing import Any

from duplexagent.core.events import FrontendCommand
from duplexagent.core.task import TaskRecord
from duplexagent.harness.base import ConductorModule, DeliveryPlan, Genome, HarnessContext, HoldDecision, ProgressUpdate


class Conductor(ConductorModule):
    def __init__(self, genome: Genome) -> None:
        super().__init__(genome)
        self.cfg = genome.json("conductor")
        self._nudged: dict[tuple[str, int], int] = {}

    # -- speech requests after the harness spoke through the frontend ------------------------
    def after_receipt(self, ctx: HarnessContext, rec: TaskRecord, hold: HoldDecision) -> list[FrontendCommand]:
        if not ctx.capabilities.response_request:
            return []
        if hold.speak_hint:
            return [FrontendCommand.request_response(hold.speak_hint, origin="hold")]
        if self.cfg.get("speak_after_receipt") and self.cfg.get("receipt_instructions"):
            return [FrontendCommand.request_response(str(self.cfg["receipt_instructions"]), origin="conductor")]
        return []

    def after_progress(self, ctx: HarnessContext, rec: TaskRecord, upd: ProgressUpdate) -> list[FrontendCommand]:
        if upd.speak_hint and ctx.capabilities.response_request:
            return [FrontendCommand.request_response(upd.speak_hint, origin="hold")]
        return []

    def after_delivery(self, ctx: HarnessContext, rec: TaskRecord, plan: DeliveryPlan) -> list[FrontendCommand]:
        if not ctx.capabilities.response_request:
            return []
        if plan.speak_hint:
            return [FrontendCommand.request_response(plan.speak_hint, origin="deliver")]
        if self.cfg.get("speak_after_delivery") and self.cfg.get("delivery_instructions") and plan.channel != "inject_context":
            return [FrontendCommand.request_response(str(self.cfg["delivery_instructions"]), origin="conductor")]
        return []

    # -- a delivered result the frontend did not voice ---------------------------------------
    def delivery_watch_ms(self, ctx: HarnessContext, rec: TaskRecord, plan: DeliveryPlan) -> int | None:
        w = self.cfg.get("delivery_watch_ms")
        return int(w) if w else None

    def on_delivery_silent(self, ctx: HarnessContext, rec: TaskRecord, silent_ms: int) -> list[FrontendCommand]:
        key = (rec.task_id, rec.version)
        if self._nudged.get(key, 0) >= int(self.cfg.get("max_nudges_per_task", 1)):
            return []
        if not ctx.capabilities.response_request:
            return []
        self._nudged[key] = self._nudged.get(key, 0) + 1
        answer = rec.result.spoken_answer.strip() if rec.result is not None and rec.result.status != "error" else ""
        if answer:
            instr = str(self.cfg.get("nudge_instructions") or "You received the result of the task the user asked for and have not told them yet. Tell them now, in one or two sentences, in your own voice.")
            text = "[TASK RESULT] " + answer
        else:
            instr = str(self.cfg.get("failure_nudge_instructions") or "The task the user asked for could not be finished and you have not told them yet. Say so now in one short sentence in the user's language and offer to try again. Do not call tools.")
            text = "[TASK FAILED] " + rec.spec.objective.strip()[:200]
        if self.cfg.get("nudge_channel") == "inject_context" and ctx.capabilities.mid_session_context_injection:
            return [FrontendCommand.inject_context(text, "tool", origin="conductor", instructions=instr)]
        return [FrontendCommand.request_response(instr, origin="conductor")]

    def on_frontend_event(self, ctx: HarnessContext, ev: Any) -> list[FrontendCommand]:
        return []


__all__ = ["Conductor"]
