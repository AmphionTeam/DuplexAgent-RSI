"""Assist: weak help for a frontend that should delegate and does not (or does not finish).

Data surface ``assist/config.json``::

    {
      "enabled": false,                 # locked: rsi.loop unlocks, rsi.patch enforces (see below)
      "decoder_trigger": {              # form D: positive-trigger tool_choice for the frontend decoder
        "enabled": true,
        "cues": [regex, ...],           #   matched (case-insensitive) against the frontend's OWN ASR
        "negative_cues": [regex, ...],  #   any match vetoes the trigger
        "option_letters": 2,            #   >= this many distinct isolated a/b/c/d = spoken MCQ
        "min_words": 3                  #   shorter user turns never trigger
      },
      "complete_partial_calls": true,   # form A: streamed call whose `.done` never arrives
      "partial_timeout_ms": 2500,       # ...after this long with no `.done`
      "promise_guard": true,            # form B: final agent transcript commits to act, no call
      "promise_patterns": [...],        # regexes over the frontend's own final transcript
      "promise_window_ms": 12000,       # the commitment must follow the user turn within this
      "min_objective_words": 3,         # user turn shorter than this is not a task
      "max_assists_per_user_turn": 1,
      "handoff_tool": "spawn_task"
    }

Contract (ARCHITECTURE.md P1, refined): a task may only start from a frontend handoff
signal. Assist adds no new *source* of signals and never manufactures a task from user
ASR: form D only *configures* the frontend (a ``tool_choice`` value, a standard
session.update field) and the frontend's own decoder decides, on its own ASR, whether to
open a real call; forms A/B complete a signal the frontend itself emitted in an unusable
form, binding the objective to the settled ASR turn exactly as Intake does for a call
with missing arguments.

What each form needs from the frontend (``FrontendCapabilities.assist_channels``):

* ``decoder_trigger``: ``"smart-required" in tool_choice_modes`` (a runtime with decoder-side
  tool_choice, SimFrontend). With ``tool_choice_spec`` the cue list travels with the request; without
  it the plain string is sent and the frontend's built-in cues apply. The call is real,
  so slot, receipt and spoken result are the frontend's (P2/P3/P5 untouched). Trade-off
  the cues control: recall on backend-needed turns vs. extra delegation on direct turns.
* ``partial_call``: the adapter streams calls (``tool_call_deltas``). The slot is real, so
  the result is delivered as a normal ``function_call_output`` on the same ``call_id``.
* ``promise``: a context channel (``mid_session_context_injection``) because no slot was
  opened. On a frontend without one the result could not be voiced, so this form is skipped and the skip is traced (``module/assist_skipped``).

Lock: ``enabled`` may only become ``true`` after the RSI loop has *unlocked* the module,
which it does when three consecutive rounds targeting
``missed_delegation|policy`` failed - i.e. once the frontend has been shown not to follow
any policy text. Until then a candidate that flips the flag fails validation.
"""

from __future__ import annotations

import json
import re
from typing import Any

from duplexagent.core.events import FrontendEvent, HandoffSignal
from duplexagent.harness.base import AssistModule, Genome, HarnessContext

DEFAULT_PROMISE_PATTERNS: list[str] = [
    r"\b(?:let me|i(?:'ll| will|'m going to| am going to)) (?:just |go |quickly )?(?:check|look|find|calculate|compute|get|book|search|schedule|set|handle|work on|take care of|figure)\b",
    r"\bi can (?:check|look (?:that|it|this) up|find|handle|book) (?:that|it|this|those)\b",
    r"\b(?:one moment|give me a (?:second|moment|sec)|hold on|bear with me|looking (?:that|it|this) up|checking (?:that|it|this|now))\b",
]

# Positive cues for form D, grouped by what the backend is needed for. Seeded by hand; the RSI proposer tunes
# them against missed_delegation vs extra_delegation on the round pool.
DEFAULT_TRIGGER_CUES: list[str] = [
    # live / retrieval
    r"\b(?:news|headlines?|current events|breaking|weather|forecast|air quality|stock|exchange rate|currency|price of|how much (?:is|does|are))\b",
    r"\b(?:look ?up|search|find (?:me|out)?|fetch|retriev\w*|track|check (?:the|my|if|whether)|details about|statistics)\b",
    # actions / tools
    r"\b(?:book|reserve|order|schedule|set (?:a|an|the)? ?(?:reminder|alarm|timer)|remind me|send (?:a|an)? ?(?:message|email|text)|call|navigate|directions?|driving time|translate|convert|conversion)\b",
    r"\b(?:flights?|hotels?|apartments?|rental|products?|orders?|cart|buy|mortgage|autopay|license)\b",
    # calculation
    r"\b(?:calculate|calculation|compute|percent|percentage|equation|formula|plus|minus|times|divided|multiplied|square root|squared|cubed|total|sum of|average|median|probability|how many)\b",
    # structured choice / knowledge that the frontend answers wrongly
    r"\b(?:multiple choice|which of the following|which of these|select one|choose (?:a|b|c|d)|answer to the above|option [abcd])\b",
    r"\b(?:compare|comparison|predict\w*|regression|plan (?:a|an|my)|itinerary|recipe|ingredients?|servings?)\b",
]

DEFAULT_TRIGGER_NEGATIVE_CUES: list[str] = [
    r"^(?:hi|hello|hey|thanks?|thank you|okay|ok|yes|no|bye|goodbye)\b",
]

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "lock": "off by default; rsi.loop unlocks after 3 consecutive failed rounds on missed_delegation|policy; validation rejects enabled=true before that",
    "decoder_trigger": {
        "enabled": True,
        "cues": DEFAULT_TRIGGER_CUES,
        "negative_cues": DEFAULT_TRIGGER_NEGATIVE_CUES,
        "option_letters": 2,
        "min_words": 3,
    },
    "complete_partial_calls": True,
    "partial_timeout_ms": 2500,
    "promise_guard": True,
    "promise_patterns": DEFAULT_PROMISE_PATTERNS,
    "promise_window_ms": 12000,
    "min_objective_words": 3,
    "max_assists_per_user_turn": 1,
    "handoff_tool": "spawn_task",
}


class Assist(AssistModule):
    def __init__(self, genome: Genome) -> None:
        super().__init__(genome)
        self.cfg: dict[str, Any] = {**DEFAULT_CONFIG, **genome.json("assist", default={})}
        self._promise = [re.compile(p, re.I) for p in self.cfg.get("promise_patterns") or []]
        # streamed calls seen: call_id -> {name, arguments(text), t_first, t_last}
        self._partial: dict[str, dict[str, Any]] = {}
        self._done_calls: set[str] = set()
        self._last_handoff_ms = -10**9
        self._assists_for_turn: tuple[int, int] = (-1, 0)  # (user_turn_ms, count)
        self._skipped: set[tuple[str, int]] = set()

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled"))

    # form D --------------------------------------------------------------- #
    def trigger_spec(self) -> dict[str, Any] | None:
        """The positive-trigger ``tool_choice`` object, or None when form D is off."""
        dt = self.cfg.get("decoder_trigger") or {}
        if not self.enabled or not dt.get("enabled", True):
            return None
        cues = [c for c in (dt.get("cues") or []) if isinstance(c, str) and c.strip()]
        if not cues and not int(dt.get("option_letters") or 0):
            return None
        for c in cues + list(dt.get("negative_cues") or []):
            re.compile(c)  # a bad regex fails here (candidate validation), not in the frontend
        return {
            "type": "smart-required",
            "cues": cues,
            "negative_cues": [c for c in (dt.get("negative_cues") or []) if isinstance(c, str) and c.strip()],
            "option_letters": int(dt.get("option_letters") or 0),
            "min_words": int(dt.get("min_words") or 1),
        }

    def tool_choice(self, caps: Any, base: Any) -> Any:
        """Replace Policy's ``tool_choice`` with the trigger spec where the frontend's decoder
        honours it. Policy's own value wins when it is stricter than auto ("required"/"none")."""
        spec = self.trigger_spec()
        if spec is None or "decoder_trigger" not in caps.assist_channels:
            return base
        if isinstance(base, str) and base not in ("auto", "smart-required"):
            return base
        return spec if caps.tool_choice_spec else "smart-required"

    def would_trigger(self, user_text: str) -> bool:
        """Reference implementation of the frontend-side cue match (SimFrontend and tests use
        it; a decoder-side runtime applies the same rule on its own transcript)."""
        spec = self.trigger_spec()
        return spec is not None and cue_match(user_text, spec)

    # ------------------------------------------------------------------ #
    def observe(self, ctx: HarnessContext, ev: FrontendEvent) -> list[HandoffSignal]:
        # bookkeeping happens even when disabled so an enable mid-campaign has state; nothing is emitted
        if ev.type == "agent_handoff" and ev.handoff is not None:
            self._done_calls.add(ev.handoff.call_id)
            self._partial.pop(ev.handoff.call_id, None)
            self._last_handoff_ms = ev.t_ms
        elif ev.type == "agent_handoff_partial" and ev.handoff is not None:
            h = ev.handoff
            if h.call_id not in self._done_calls:
                p = self._partial.setdefault(h.call_id, {"name": h.name, "arguments": "", "t_first": ev.t_ms, "t_last": ev.t_ms})
                p["name"] = h.name or p["name"]
                if isinstance(h.arguments, str):
                    p["arguments"] = h.arguments  # adapters send the accumulated text
                elif h.arguments:
                    p["arguments"] = json.dumps(h.arguments)
                p["t_last"] = ev.t_ms
        if not self.enabled:
            return []
        out: list[HandoffSignal] = []
        out += self._complete_partials(ctx, ev.t_ms)
        if ev.type == "agent_transcript" and ev.final and ev.text:
            sig = self._promise_guard(ctx, ev)
            if sig is not None:
                out.append(sig)
        return out

    # ------------------------------------------------------------------ #
    def _budget_ok(self, ctx: HarnessContext) -> bool:
        turn_ms = ctx.memory.last_user_turn_ms()
        t, n = self._assists_for_turn
        if t != turn_ms:
            self._assists_for_turn = (turn_ms, 0)
            n = 0
        return n < int(self.cfg.get("max_assists_per_user_turn", 1))

    def _spend(self) -> None:
        t, n = self._assists_for_turn
        self._assists_for_turn = (t, n + 1)

    def _skip(self, ctx: HarnessContext, form: str, reason: str, **data: Any) -> None:
        key = (form + reason, ctx.memory.last_user_turn_ms())
        if key in self._skipped:
            return
        self._skipped.add(key)
        ctx.decide("assist", "assist_skipped", form=form, reason=reason, **data)

    def _objective(self, ctx: HarnessContext) -> str:
        return (ctx.memory.settled_user_text(ctx.now) or "").strip()

    # form A --------------------------------------------------------------- #
    def _complete_partials(self, ctx: HarnessContext, now_ms: int) -> list[HandoffSignal]:
        if not self.cfg.get("complete_partial_calls") or not self._partial:
            return []
        if "partial_call" not in ctx.capabilities.assist_channels:
            for cid in list(self._partial):
                self._skip(ctx, "partial_call", "frontend_has_no_call_stream", call_id=cid)
            self._partial.clear()
            return []
        timeout = int(self.cfg.get("partial_timeout_ms", 2500))
        out: list[HandoffSignal] = []
        for cid, p in list(self._partial.items()):
            if now_ms - p["t_last"] < timeout:
                continue
            self._partial.pop(cid, None)
            if not self._budget_ok(ctx):
                self._skip(ctx, "partial_call", "budget_exhausted", call_id=cid)
                continue
            args: dict[str, Any] = {}
            complete = False
            try:
                parsed = json.loads(p["arguments"]) if p["arguments"] else {}
                if isinstance(parsed, dict):
                    args, complete = parsed, True
            except json.JSONDecodeError:
                args = _salvage_json(p["arguments"])
            # a truncated stream carries a truncated objective: prefer the user's settled words
            # (what Intake does for a call with missing arguments); the fragment is the fallback
            objective = (str(args.get("objective") or "").strip() if complete else "") or self._objective(ctx) or str(args.get("objective") or "").strip()
            if len(objective.split()) < int(self.cfg.get("min_objective_words", 3)):
                self._skip(ctx, "partial_call", "no_objective", call_id=cid)
                continue
            args["objective"] = objective
            self._spend()
            self._done_calls.add(cid)
            ctx.decide("assist", "assist_completed", form="partial_call", call_id=cid, name=p["name"], evidence_t_ms=p["t_first"], waited_ms=now_ms - p["t_last"], objective=objective[:160])
            out.append(HandoffSignal(call_id=cid, name=p["name"] or str(self.cfg.get("handoff_tool", "spawn_task")), arguments=args, channel="function_call", assisted="partial_call", raw={"type": "assist.partial_call", "evidence_t_ms": p["t_first"], "streamed_arguments": p["arguments"][:300]}))
        return out

    # form B --------------------------------------------------------------- #
    def _promise_guard(self, ctx: HarnessContext, ev: FrontendEvent) -> HandoffSignal | None:
        if not self.cfg.get("promise_guard") or not self._promise:
            return None
        text = ev.text.strip()
        if not any(p.search(text) for p in self._promise):
            return None
        turn_ms = ctx.memory.last_user_turn_ms()
        if turn_ms < 0 or ev.t_ms - turn_ms > int(self.cfg.get("promise_window_ms", 12000)):
            return None
        if self._last_handoff_ms >= turn_ms or ctx.ledger.active_tasks():
            return None  # the frontend did delegate (or a task is already running): nothing to complete
        if "promise" not in ctx.capabilities.assist_channels:
            self._skip(ctx, "promise", "frontend_has_no_context_channel", agent_text=text[:120])
            return None
        objective = self._objective(ctx)
        if len(objective.split()) < int(self.cfg.get("min_objective_words", 3)):
            self._skip(ctx, "promise", "no_objective", agent_text=text[:120])
            return None
        if not self._budget_ok(ctx):
            self._skip(ctx, "promise", "budget_exhausted", agent_text=text[:120])
            return None
        self._spend()
        call_id = f"assist-{ctx.session_id[-6:] or 'x'}-{ev.t_ms}"
        self._last_handoff_ms = ev.t_ms
        ctx.decide("assist", "assist_completed", form="promise", call_id=call_id, evidence_t_ms=ev.t_ms, agent_text=text[:160], objective=objective[:160])
        return HandoffSignal(call_id=call_id, name=str(self.cfg.get("handoff_tool", "spawn_task")), arguments={"objective": objective}, channel="assist_promise", assisted="promise", raw={"type": "assist.promise", "evidence_t_ms": ev.t_ms, "agent_text": text[:200]})


def cue_match(text: str, spec: dict[str, Any]) -> bool:
    """Cue match on normalised text: negative cues veto, then any positive cue fires."""
    normalized = " ".join(re.sub(r"[^a-z0-9' ]+", " ", (text or "").lower()).split())
    if not normalized or len(normalized.split()) < int(spec.get("min_words") or 1):
        return False
    if any(re.search(p, normalized, re.I) for p in spec.get("negative_cues") or []):
        return False
    k = int(spec.get("option_letters") or 0)
    if k and len(set(re.findall(r"\b[abcd]\b", normalized))) >= k:
        return True
    return any(re.search(p, normalized, re.I) for p in spec.get("cues") or [])


def _salvage_json(text: str) -> dict[str, Any]:
    """Best-effort read of a truncated JSON object: complete string values, drop the tail."""
    m = re.search(r'"objective"\s*:\s*"([^"]*)', text)
    return {"objective": m.group(1)} if m else {}


__all__ = ["Assist", "DEFAULT_CONFIG", "DEFAULT_PROMISE_PATTERNS", "DEFAULT_TRIGGER_CUES", "cue_match"]
