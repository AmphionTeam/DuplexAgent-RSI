"""Demo intake: explicit ``replace_task`` handling and *frontend call passthrough*.

When the speech frontend calls one of the environment's own functions natively, the live adapter
normalises the signal to ``spawn_task`` and keeps the function name and arguments in
``signal.raw`` (``frontend_tool`` / ``frontend_arguments``). Without them the worker re-derives
the call from the ASR transcript alone, which is where most BFCL losses came from (garbled
names and numbers, fan-out, re-calls). This intake:

* records every native call of the turn on the task spec (``constraints.frontend_calls``) so the
  worker can hand them to the backend as the voice model's own reading of the audio;
* treats further native calls arriving within ``same_turn_ms`` of a task of the same turn as part
  of that turn (BFCL parallel items: N calls in one response). While the task's worker has not
  started they are appended to it; once it is running (the worker request is built at start, so
  an appended call would be lost) a *sibling* task is opened carrying the new call plus the list of
  calls its siblings already made, so nothing is dropped and nothing is repeated;
* builds the objective from the native call when ASR has not settled yet (the call often lands
  before the transcript), instead of rejecting the signal as ``empty_objective``.

Config (``intake/config.json``): ``same_turn_ms`` (default 4000), ``same_turn_similarity`` (default 0.5).
"""

from __future__ import annotations

import json
import re
from typing import Any

from duplexagent.core.events import HandoffSignal
from duplexagent.core.task import TaskRelation, TaskSpec
from duplexagent.harness.base import HarnessContext, IntakeDecision
from duplexagent.demo_qwen.perform import ACTIONS, _ALIASES
from duplexagent.harness.intake import Intake as DefaultIntake
from duplexagent.harness.textutil import parse_arguments


def _frontend_call(signal: HandoffSignal) -> dict[str, Any] | None:
    name = str((signal.raw or {}).get("frontend_tool") or "").strip()
    if not name:
        return None
    args, _ = parse_arguments((signal.raw or {}).get("frontend_arguments"))
    return {"name": name, "arguments": args}


def _same_call(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return a.get("name") == b.get("name") and json.dumps(a.get("arguments"), sort_keys=True) == json.dumps(b.get("arguments"), sort_keys=True)


def _tokens(text: str) -> set[str]:
    """Words of three or more letters; Chinese, which has no spaces, as character pairs."""
    low = text.lower()
    out = {t for t in re.sub(r"[^a-z0-9]+", " ", low).split() if len(t) > 2}
    for run in re.findall(r"[\u4e00-\u9fff]+", low):
        out |= {run[i : i + 2] for i in range(len(run) - 1)}
    return out


def _restates(text: str, stem: str) -> bool:
    """``text`` contains (most of) ``stem``'s words: a restatement or extension of it."""
    ws, wt = _tokens(stem), _tokens(text)
    return bool(ws) and len(ws & wt) / len(ws) >= 0.8


_OPTION_PUNCT = re.compile(r"(?<![A-Za-z])([ABCDabcd])[\.\):,]")
_OPTION_BARE = re.compile(r"(?<![A-Za-z])([BCD])\s+(?=[A-Za-z\$\d])")
_MCQ_ASK = re.compile(r"(answer to the above|select one of the following|multiple[- ]choice question)", re.I)


def _spoken_mcq(text: str) -> bool:
    """Spoken-transcript MCQ: options may arrive as 'b, delta winding c, ...' (commas, lower case)
    or be announced ('select one of the following a, b, c, or d')."""
    letters = {m.group(1).upper() for m in _OPTION_PUNCT.finditer(text)} | {m.group(1) for m in _OPTION_BARE.finditer(text)}
    return len(letters) >= 3 or bool(_MCQ_ASK.search(text))


def _similar_text(a: str, b: str, threshold: float) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    return bool(ta and tb) and len(ta & tb) / len(ta | tb) >= threshold


# Words that name a body action, not another task. "别查了，跳个舞" is still a cancel.
_BODY_WORDS = tuple(sorted(set(ACTIONS) | set(_ALIASES), key=len, reverse=True))


class Intake(DefaultIntake):
    def __init__(self, genome) -> None:  # type: ignore[no-untyped-def]
        super().__init__(genome)
        self.same_turn_ms = int(self.cfg.get("same_turn_ms", 4000))
        self.same_turn_similarity = float(self.cfg.get("same_turn_similarity", 0.5))
        self._sig: HandoffSignal | None = None

    def _bare_stop(self, text: str) -> bool:
        """A stop phrase plus a body action, with no other subject named."""
        raw = text or ""
        low = raw.lower()
        if not any(str(c).lower() in low for c in self.cancel_cues):
            return False
        out = raw
        for word in _BODY_WORDS:
            if re.search(r"[A-Za-z]", word):
                out = re.sub(rf"\b{re.escape(word)}\b", " ", out, flags=re.I)
            else:
                out = out.replace(word, " ")
        for cue in sorted((str(c) for c in self.cancel_cues), key=len, reverse=True):
            if re.search(r"[A-Za-z]", cue):
                out = re.sub(rf"\b{re.escape(cue)}\b", " ", out, flags=re.I)
            else:
                out = out.replace(cue, " ")
        return not self.content_pieces(out)

    def best_control_target(self, ctx: HarnessContext, text: str, active: list[Any]):
        if active and self._bare_stop(text):
            return active[-1]
        return super().best_control_target(ctx, text, active)

    def control_targets(self, ctx: HarnessContext, text: str, objective: str) -> bool:
        if self._bare_stop(text):
            return True
        return super().control_targets(ctx, text, objective)

    # ------------------------------------------------------------------ #
    def parse(self, ctx: HarnessContext, signal: HandoffSignal) -> IntakeDecision:
        self._sig = signal
        try:
            return self._parse(ctx, signal)
        finally:
            self._sig = None

    def _parse(self, ctx: HarnessContext, signal: HandoffSignal) -> IntakeDecision:
        fcall = _frontend_call(signal)
        active = ctx.ledger.active_tasks()

        # A native environment call while a task of the same user turn is in flight: the frontend
        # emitted several calls for one utterance. Attach it to that task instead of opening another.
        if fcall is not None and signal.name in ("spawn_task",) and active:
            turn = [r for r in active if ctx.now - r.accepted_ms <= self.same_turn_ms]
            if turn:
                if any(_same_call(c, fcall) for r in turn for c in r.spec.constraints.get("frontend_calls", [])):
                    return IntakeDecision(valid=True, control="ignore", reason="duplicate_handoff", target_task_id=turn[-1].task_id, repairs=["same_turn_native_call_repeated"])
                # Prefer a task of this turn whose worker has not started: the call still reaches it.
                pending = [r for r in turn if r.status == "accepted"]
                if pending:
                    rec = pending[-1]
                    self._append_call(ctx, rec, fcall)
                    return IntakeDecision(valid=True, control="ignore", reason="duplicate_handoff", target_task_id=rec.task_id, repairs=["same_turn_native_call"])
                # Every task of this turn is already running: a call appended now would never be
                # executed (the worker request is built at start). Open a sibling task that carries
                # this call and knows which calls its siblings already made.
                return self._sibling(ctx, signal, fcall, turn)

        if signal.name == "refine_task":
            return self._refine(ctx, signal)

        if signal.name != "replace_task":
            decision = super().parse(ctx, signal)
            if decision.valid and decision.control == "ignore" and decision.reason == "duplicate_handoff" and fcall is not None and decision.target_task_id:
                rec = ctx.ledger.get(decision.target_task_id)
                if rec is not None:
                    self._append_call(ctx, rec, fcall)
                return decision
            if signal.name == "spawn_task" and active and decision.valid and decision.control == "delegate" and decision.spec is not None and fcall is None:
                # a re-phrased spawn_task for the request that is already running (same turn, similar words)
                rec = active[-1]
                if ctx.now - rec.accepted_ms <= self.same_turn_ms and rec.spec.relation.kind == "new" and self._similar(rec.spec.objective, decision.spec.objective) and not self._slot_conflict(rec.spec.objective, decision.spec.objective):
                    return IntakeDecision(valid=True, control="ignore", reason="duplicate_handoff", target_task_id=rec.task_id, repairs=decision.repairs + ["same_turn_rephrased"])
            if decision.valid and decision.control == "delegate" and decision.spec is not None and fcall is not None:
                decision.spec.constraints["frontend_calls"] = [fcall]
                decision.spec.repairs.append("frontend_call_recorded")
                decision.repairs.append("frontend_call_recorded")
            # Whether a plain spawn_task cancels, replaces or refines the running work is the
            # ``intake.control`` decision; the default Intake has already asked it on the user's
            # settled words and stripped a leading dismissal from a replacement.
            return decision

        if len(active) > 1 or ctx.extra.get("agent_windows") is not None:
            # which task is replaced is the default intake's call: the window or id the
            # frontend passed, else the one the user named; "the latest" may be another window's
            return super().parse(ctx, signal)
        decision = super().parse(ctx, signal.model_copy(update={"name": "spawn_task"}))
        if not active or not decision.valid or decision.control != "delegate" or decision.spec is None:
            return decision
        decision.spec.relation = TaskRelation(kind="replace", target_task_id=active[-1].task_id, rationale="explicit_replace_tool")
        decision.spec.raw_call["name"] = signal.name
        decision.spec.repairs.append("explicit_replace_tool")
        decision.repairs.append("explicit_replace_tool")
        return decision

    # ------------------------------------------------------------------ #
    def _append_call(self, ctx: HarnessContext, rec: Any, fcall: dict[str, Any]) -> None:
        calls = rec.spec.constraints.setdefault("frontend_calls", [])
        if any(_same_call(c, fcall) for c in calls):
            return
        calls.append(fcall)
        ctx.decide("intake", "frontend_call_appended", task_id=rec.task_id, version=rec.version, name=fcall["name"], n_calls=len(calls), late=rec.status != "accepted")

    def _refine(self, ctx: HarnessContext, signal: HandoffSignal) -> IntakeDecision:
        """refine_task: a *restatement* of the running request (the complete question after a
        stem-only handoff, see conductor.mcq_completion) replaces the objective instead of being
        appended as a correction; a restatement of what is already running is a duplicate."""
        decision = super().parse(ctx, signal)
        if not decision.valid or decision.control != "delegate" or decision.spec is None:
            return decision
        _, args, _ = self._canonicalise(signal)
        correction = str(args.get("objective") or args.get("correction") or args.get("query") or "").strip()
        if not correction:
            return decision
        target = decision.spec.relation.target_task_id if decision.spec.relation.kind == "refine" else ""
        prev = ctx.ledger.get(target) if target else None
        if prev is not None and _restates(correction, prev.spec.objective):
            if _similar_text(correction, prev.spec.objective, 0.9):
                return IntakeDecision(valid=True, control="ignore", reason="duplicate_handoff", target_task_id=prev.task_id, repairs=decision.repairs + ["refine_restates_running_task"])
            decision.spec.objective = correction
            decision.spec.kind = self._kind(ctx, correction)
            decision.spec.constraints.update(self._constraints(correction, ctx))
            decision.spec.repairs.append("refine_is_full_restatement")
            decision.repairs.append("refine_is_full_restatement")
        return decision

    def _sibling(self, ctx: HarnessContext, signal: HandoffSignal, fcall: dict[str, Any], turn: list[Any]) -> IntakeDecision:
        done = [c for r in turn for c in r.spec.constraints.get("frontend_calls", [])]
        objective = f"Call {fcall['name']} with {json.dumps(fcall['arguments'], ensure_ascii=False)}"
        repairs = ["same_turn_native_call_split"]
        spec = TaskSpec(
            objective=objective,
            kind="action",
            relation=TaskRelation(kind="new", rationale=f"same_turn_sibling:{turn[-1].task_id}"),
            raw_call={"name": signal.name, "arguments": signal.arguments, "channel": signal.channel, "call_id": signal.call_id},
            settled_asr=ctx.memory.settled_user_text(ctx.now),
            recent_turns=ctx.memory.recent_turns(),
            prior_results=ctx.memory.prior_results(),
            constraints={**self._constraints(objective, ctx), "frontend_calls": [fcall], "sibling_calls_done": done, "sibling_of": [r.task_id for r in turn]},
            repairs=list(repairs),
        )
        ctx.decide("intake", "frontend_call_split", sibling_of=turn[-1].task_id, name=fcall["name"], n_done=len(done))
        return IntakeDecision(valid=True, control="delegate", spec=spec, repairs=repairs)

    def _similar(self, a: str, b: str) -> bool:
        ta, tb = _tokens(a), _tokens(b)
        if not ta or not tb:
            return False
        return len(ta & tb) / len(ta | tb) >= self.same_turn_similarity

    def _constraints(self, objective: str, ctx: HarnessContext) -> dict[str, Any]:
        c = super()._constraints(objective, ctx)
        if "answer_format" not in c and _spoken_mcq(objective):
            c["answer_format"] = "mcq_letter"
        return c

    def _objective(self, ctx: HarnessContext, args: dict[str, Any], repairs: list[str]) -> str:
        objective = super()._objective(ctx, args, repairs)
        if objective:
            return objective
        fcall = _frontend_call(self._sig) if self._sig is not None else None
        if fcall is None:
            return objective
        repairs.append("objective_from_frontend_call")
        return f"Call {fcall['name']} with {json.dumps(fcall['arguments'], ensure_ascii=False)}"
