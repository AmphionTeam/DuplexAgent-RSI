"""Deliver: when and how a committed result reaches the frontend.

The ledger already guarantees the result is current and undelivered. Deliver
decides *timing* (interleave "at a moment appropriate to what the user is
doing") and *rendering* (speakable, bounded, frontend-safe), and picks the
channel the frontend supports.

Editable data surface: ``genome/deliver/config.json``
  quiet_ms            required silence before delivering (0 = immediately)
  max_wait_ms         after this, deliver even if not quiet (never lose a result)
  wait_if_user_speaking   do not deliver while the user is talking
  wait_if_agent_speaking  do not deliver while the frontend is talking
  never_over_user     keep waiting past max_wait_ms while the user is still speaking
  after_user_turn_ms  wait this long after the user's last sentence, for a call on it (0 = off)
  result_template     payload rendered with {spoken_answer, summary, task_id}
  update_note         the payload's note when the result answers a corrected request (version > 1)
  speak_hint          response.create instruction (or null to rely on the payload)
  failure_template    payload for failed tasks
  max_words           trim spoken_answer
"""

from __future__ import annotations

from typing import Any

from duplexagent.core.task import TaskRecord
from duplexagent.harness.base import DeliverModule, DeliveryPlan, Genome, HarnessContext
from duplexagent.harness.textutil import to_ascii, truncate_words


class Deliver(DeliverModule):
    def __init__(self, genome: Genome) -> None:
        super().__init__(genome)
        self.cfg = genome.json("deliver")
        self.quiet_ms = int(self.cfg.get("quiet_ms", 300))
        self.max_wait_ms = int(self.cfg.get("max_wait_ms", 6000))
        self.wait_user = bool(self.cfg.get("wait_if_user_speaking", True))
        self.wait_agent = bool(self.cfg.get("wait_if_agent_speaking", True))
        self.max_words = int(self.cfg.get("max_words", 70))
        self.never_over_user = bool(self.cfg.get("never_over_user", False))
        self.after_user_turn_ms = int(self.cfg.get("after_user_turn_ms", 0))

    def plan(self, ctx: HarnessContext, rec: TaskRecord, *, waited_ms: int) -> DeliveryPlan:
        mem = ctx.memory
        caps = ctx.capabilities
        slot_ms = int(getattr(caps, "result_slot_ms", 0) or 0)
        age_ms = ctx.now - (rec.spec.created_ms or rec.accepted_ms)
        # A frontend with a result slot (``result_slot_ms``) drops a tool output that arrives
        # after the call's speaking window and does not keep it as context. Deliver before that, even if someone is still talking.
        slot_closing = bool(slot_ms) and age_ms >= max(slot_ms - 2_000, 0)
        if not slot_closing and waited_ms < self.max_wait_ms:
            if self.wait_user and mem.user_speaking:
                return DeliveryPlan(action="wait", reason="user_speaking", recheck_ms=caps.tick_ms)
            if self.wait_agent and mem.agent_speaking:
                return DeliveryPlan(action="wait", reason="agent_speaking", recheck_ms=caps.tick_ms)
            if self.after_user_turn_ms and 0 <= ctx.now - mem.last_user_turn_ms() < self.after_user_turn_ms:
                # The user just finished a sentence and the frontend may be about to issue a
                # status call (e.g. "are those two tasks done?"); that reply will carry this result.
                return DeliveryPlan(action="wait", reason="user_turn_just_ended", recheck_ms=caps.tick_ms)
            if self.quiet_ms and not mem.is_quiet(ctx.now, self.quiet_ms):
                remaining = max(self.quiet_ms - mem.quiet_for_ms(ctx.now), caps.tick_ms // 2)
                return DeliveryPlan(action="wait", reason="not_quiet", recheck_ms=remaining)
        if self.never_over_user and mem.user_speaking and not slot_closing:
            # past max_wait_ms the result is normally forced out; not on top of the user's own speech
            return DeliveryPlan(action="wait", reason="user_speaking_after_max_wait", recheck_ms=caps.tick_ms)
        assert rec.result is not None
        spoken = truncate_words(rec.result.spoken_answer.strip(), int(rec.spec.constraints.get("max_words", self.max_words)))
        if caps.ascii_only:
            spoken = to_ascii(spoken)
        tmpl = self.cfg.get("result_template", {"status": "completed", "task_id": "{task_id}", "spoken_answer": "{spoken_answer}", "note": "Speak spoken_answer to the user now, in your own voice. Lead with the conclusion."})
        payload = _render(tmpl, spoken_answer=spoken, summary=rec.result.summary[:300], task_id=rec.task_id)
        if rec.version > 1:
            payload["note"] = str(self.cfg.get("update_note") or 'First say a short "Updating that." in the user\'s language as a whole sentence, then say spoken_answer. Finish every word. Do not call a tool.')
        window = ((rec.result.raw or {}).get("agent") or {}).get("window")
        if isinstance(window, dict) and window.get("window"):
            # lets the voice model address this conversation later ("tell window 2 to ...")
            payload["window"] = window["window"]
            if window.get("topic"):
                payload["window_topic"] = str(window["topic"])
        payload = _bound(payload, caps.max_tool_output_chars)
        channel = self._channel(ctx, rec)
        hint = self.cfg.get("speak_hint")
        if hint:
            hint = hint.replace("{spoken_answer}", spoken)
        win_name = str(payload.get("window") or "")
        if win_name and payload.get("window_topic"):
            win_name = f"{win_name} ({payload['window_topic']})"
        inject_text = self._inject_text("completed_window" if win_name else "completed", spoken_answer=spoken, task_id=rec.task_id, request=_request(rec), window=win_name) if channel == "inject_context" else ""
        if slot_closing:
            reason = "slot_closing"
        elif waited_ms >= self.max_wait_ms:
            reason = "forced_after_max_wait"
        else:
            reason = "quiet"
        return DeliveryPlan(action="deliver", payload=payload, speak_hint=hint or None, channel=channel, inject_text=inject_text, reason=reason)

    def render_failure(self, ctx: HarnessContext, rec: TaskRecord) -> DeliveryPlan:
        tmpl = self.cfg.get("failure_template", {"status": "failed", "task_id": "{task_id}", "note": "The background task failed. Apologize briefly and offer to try again."})
        err = (rec.result.error if rec.result else "")[:120]
        payload = _render(tmpl, task_id=rec.task_id, error=err)
        channel = self._channel(ctx, rec)
        inject_text = self._inject_text("failed", task_id=rec.task_id, error=err, request=_request(rec)) if channel == "inject_context" else ""
        return DeliveryPlan(action="deliver", payload=payload, channel=channel, inject_text=inject_text, reason="failure", speak_hint=self.cfg.get("failure_speak_hint"))

    # ------------------------------------------------------------------ #
    @staticmethod
    def _channel(ctx: HarnessContext, rec: TaskRecord) -> str:
        caps = ctx.capabilities
        if caps.result_channel == "inject_context" and caps.mid_session_context_injection:
            return "inject_context"  # single-use call slot already spent on the receipt (Qwen realtime)
        if caps.function_output_injection and rec.spec.raw_call.get("channel") == "function_call":
            return "handoff_result"
        return "inject_context" if caps.mid_session_context_injection else "handoff_result"

    def _inject_text(self, status: str, **kw: Any) -> str:
        """Plain-text rendering for frontends without a function-output stream
        (text-marker models). Keep the marker prefix stable: the frontend
        prompt explains what each marker means."""
        tmpls = self.cfg.get(
            "inject_templates",
            {
                "completed": "[TASK RESULT] {spoken_answer}",
                "failed": "[TASK FAILED] The background task could not be completed.",
            },
        )
        tmpl = tmpls.get(status) or tmpls.get(status.split("_")[0], "[TASK {status}]")
        try:
            return tmpl.format(status=status, **kw)
        except (KeyError, IndexError):
            return tmpl


def _request(rec: TaskRecord) -> str:
    """The request a result answers, short enough to sit in front of it."""
    return " ".join(rec.spec.objective.split())[:80]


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


def _bound(payload: dict[str, Any], max_chars: int) -> dict[str, Any]:
    import json

    if len(json.dumps(payload, ensure_ascii=False)) <= max_chars:
        return payload
    out = dict(payload)
    for key in ("summary", "spoken_answer", "note"):
        if key in out and isinstance(out[key], str):
            budget = max(40, max_chars // 2)
            out[key] = out[key][:budget]
        if len(json.dumps(out, ensure_ascii=False)) <= max_chars:
            break
    return out
