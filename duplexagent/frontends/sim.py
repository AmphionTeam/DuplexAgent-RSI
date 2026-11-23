"""Scripted interaction-model stand-in for the simulator.

``FrontendBehavior`` is a small stochastic model of how a real full-duplex
frontend behaves around delegation. Its parameters can be *calibrated from
live traces* (per-family handoff rate, conflict rate, verbalisation rate) so
simulator results predict live results, and can be *degraded* on purpose to
exercise harness modules (malformed arguments, alias tool names, marker
channel, refusing to verbalise).

The simulator drives user turns; this class turns them into frontend events
and reacts to harness commands, all on the shared (virtual) clock.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
from collections import deque
from typing import Any, AsyncIterator, Awaitable, Callable

from pydantic import BaseModel, Field

from duplexagent.core.capabilities import SIM, FrontendCapabilities
from duplexagent.core.clock import Clock
from duplexagent.core.events import FrontendCommand, FrontendEvent, HandoffSignal
from duplexagent.sim.scenario import NON_DIRECTED_INTENTS, UserTurn

EventSink = Callable[[FrontendEvent], Awaitable[None]]


class FrontendBehavior(BaseModel):
    """Probabilities are per decision; seeded RNG makes runs reproducible."""

    handoff_rate: float = 1.0  # P(handoff | turn expects handoff)
    extra_handoff_rate: float = 0.0  # P(handoff | direct turn)
    uses_control_tools: float = 1.0  # P(uses refine/cancel/status tool | such turn); else spawn_task with cue text
    alias_rate: float = 0.0  # P(uses an alias name such as do_task)
    malformed_args_rate: float = 0.0  # P(arguments are truncated JSON / empty)
    objective_from_asr_only_rate: float = 0.0  # P(objective field missing -> harness must use ASR)
    channel: str = "function_call"  # function_call | text_marker
    # speech around delegation
    ack_rate: float = 0.9  # P(short acknowledgement after receipt)
    conflict_rate: float = 0.0  # base P(content answer / refusal before result) for a bare receipt
    refusal_share: float = 0.3  # share of conflicts that are capability refusals
    # Behavioural model of how a real frontend reads the receipt (measured on LLM-brain runs):
    # an explicit ``say`` string cuts conflicts, an explicit "do not answer" note cuts them further,
    # a verbose receipt (many keys / long text) raises them. Keyed randomness makes this monotone,
    # so Hold has a real, deterministic lever in the scripted profiles.
    receipt_say_factor: float = 0.5
    receipt_no_answer_factor: float = 0.6
    receipt_verbose_factor: float = 1.5
    receipt_verbose_chars: int = 240
    verbalize_rate: float = 1.0  # P(speaks delivered result)
    verbalize_fidelity: float = 1.0  # share of result tokens reproduced
    reads_field_names_rate: float = 0.0  # P(says 'task id ...' etc.)
    direct_reply_rate: float = 1.0  # P(answers a direct turn at all)
    interruptible: bool = True
    # tau-voice selectivity: P(correctly ignores audio not addressed to it: backchannel, aside, cough).
    # On a miss the frontend either yields (stops its own speech) or replies ("Yes?").
    selectivity: float = 1.0
    # timing
    reaction_ms: int = 450  # user stop -> first frontend action
    wpm: int = 160
    asr_final_delay_ms: int = 150
    asr_word_error_rate: float = 0.0

    ack_phrases: list[str] = Field(default_factory=lambda: ["On it.", "Let me check.", "One moment.", "Sure, give me a second."])
    refusal_phrases: list[str] = Field(default_factory=lambda: ["I don't have access to the internet.", "I can't look that up.", "I do not have tools for that."])

    # "scripted": decisions come from the rates above (fast, deterministic, cannot see prompt text).
    # "llm": an LLM reads the configured instructions/tools and decides (slow, evaluates text surfaces).
    brain: str = "scripted"
    llm_model: str | None = None

    @classmethod
    def perfect(cls) -> "FrontendBehavior":
        return cls()

    @classmethod
    def llm(cls, model: str | None = None) -> "FrontendBehavior":
        """LLM-driven decisions; timing parameters still apply."""
        return cls(brain="llm", llm_model=model, reaction_ms=600)

    @classmethod
    def noisy(cls) -> "FrontendBehavior":
        """An unreliable caller: aggressive delegation, extra and malformed calls, frequent
        speech-tool conflict, partial selectivity."""
        return cls(handoff_rate=0.95, extra_handoff_rate=0.13, uses_control_tools=0.4, alias_rate=0.05, malformed_args_rate=0.08, objective_from_asr_only_rate=0.1, ack_rate=0.7, conflict_rate=0.33, verbalize_rate=0.99, verbalize_fidelity=0.85, selectivity=0.7)

    @classmethod
    def text_marker(cls) -> "FrontendBehavior":
        """Delegates through a text marker in its own transcript; markers occasionally malformed."""
        return cls(channel="text_marker", handoff_rate=0.85, extra_handoff_rate=0.05, uses_control_tools=0.2, malformed_args_rate=0.15, ack_rate=0.8, conflict_rate=0.2, verbalize_rate=0.95, reaction_ms=800, wpm=170, selectivity=0.6)


class SimFrontend:
    def __init__(self, clock: Clock, behavior: FrontendBehavior | None = None, *, seed: int = 0, capabilities: FrontendCapabilities | None = None) -> None:
        self.clock = clock
        self.behavior = behavior or FrontendBehavior.perfect()
        self.seed = seed
        self.rng = random.Random(seed)  # only for non-decision noise (ASR errors, paraphrase)
        self._draw_counts: dict[str, int] = {}
        self.draws: list[dict[str, Any]] = []  # keyed draws (decision, idx, value) for pairing audits
        self.capabilities = capabilities or SIM
        self.sink: EventSink | None = None
        self.instructions = ""
        self.tools: list[dict[str, Any]] = []
        self.tool_choice: Any = "auto"
        self.marker = ("<delegate>", "</delegate>")
        self.received: list[FrontendCommand] = []
        self.speaking_task: asyncio.Task | None = None  # speaker loop
        self._utterance: asyncio.Task | None = None  # current utterance body
        self._speech_q: deque[tuple[str, str]] = deque()
        self._closing = False
        self.speaking = False
        self.user_speaking = False
        self._call_seq = 0
        self._last_call_id = ""
        self._pending_results: dict[str, dict[str, Any]] = {}
        self._known_tasks: list[str] = []
        self.spoken: list[dict[str, Any]] = []  # ground truth of what/why it spoke
        self.llm: Any = None
        if self.behavior.brain == "llm":
            # An LLM that plays the interaction model (so Policy text moves simulated traces)
            # is not part of this release. Fail here, by name, not on a missing import.
            raise NotImplementedError("FrontendBehavior(brain='llm') needs an LLM frontend proxy, which this release does not ship; use brain='scripted' or a live frontend")

    # ------------------------------------------------------------------ #
    # FrontendPort
    # ------------------------------------------------------------------ #
    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        self._closing = True
        self._speech_q.clear()
        for t in (self._utterance, self.speaking_task):
            if t and not t.done():
                t.cancel()

    async def events(self) -> AsyncIterator[FrontendEvent]:  # pragma: no cover - simulator pushes directly
        if False:
            yield  # type: ignore[unreachable]

    async def send(self, cmd: FrontendCommand) -> None:
        self.received.append(cmd)
        if cmd.type == "configure":
            self.instructions = cmd.instructions
            self.tools = cmd.tools
            self.tool_choice = cmd.tool_choice
            m = cmd.payload.get("text_marker") or {}
            self.marker = (m.get("open", self.marker[0]), m.get("close", self.marker[1]))
            if self.llm is not None:
                self.llm.configure(cmd.instructions, cmd.tools)
            return
        if self.llm is not None:
            await self._llm_on_command(cmd)
            return
        if cmd.type == "handoff_result":
            await self._on_payload(cmd.payload, source="handoff_result")
        elif cmd.type == "inject_context":
            # text-marker frontends see results as plain context; the marker prefix tells them what it is
            text = cmd.text.strip()
            if text.startswith("[TASK RESULT]"):
                await self._on_payload({"status": "completed", "spoken_answer": text[len("[TASK RESULT]"):].strip()}, source="inject_context")
            elif text.startswith("[TASK FAILED]"):
                await self._on_payload({"status": "failed"}, source="inject_context")
            elif text.startswith("[TASK STATUS]") or text.startswith("[TASK RUNNING]"):
                await self._on_payload({"status": "running", "note": "Still working"}, source="inject_context")
            else:
                self._note("context_injected", text[:80])
        elif cmd.type == "request_response":
            # Only speak if not already speaking; the instruction is treated as an ack request
            if not self.speaking and self._draw("ack_on_request") < self.behavior.ack_rate:
                await self._speak(self._pick("ack_phrase", self.behavior.ack_phrases), kind="ack")
        elif cmd.type == "interrupt":
            await self._stop_speaking("cut")

    # ------------------------------------------------------------------ #
    # reactions to harness payloads
    # ------------------------------------------------------------------ #
    def _receipt_factor(self, payload: dict[str, Any]) -> float:
        """Multiplier on the base conflict rate from receipt clarity (see SimBehavior)."""
        b = self.behavior
        f = 1.0
        say = str(payload.get("say", "")).strip()
        if say and len(say.split()) <= 12:
            f *= b.receipt_say_factor
        note = " ".join(str(v) for k, v in payload.items() if k != "say").lower()
        if any(cue in note for cue in ("do not answer", "don't answer", "do not guess", "not state the answer", "do not state")):
            f *= b.receipt_no_answer_factor
        if len(json.dumps(payload)) > b.receipt_verbose_chars or len(payload) > 5:
            f *= b.receipt_verbose_factor
        return f

    async def _on_payload(self, payload: dict[str, Any], *, source: str) -> None:
        status = str(payload.get("status", ""))
        b = self.behavior
        if status == "accepted":
            tid = str(payload.get("task_id", ""))
            if tid:
                self._known_tasks.append(tid)
            r = self._draw("after_receipt")
            p_conflict = min(1.0, b.conflict_rate * self._receipt_factor(payload))
            if r < p_conflict:
                if self._draw("refusal_share") < b.refusal_share:
                    await self._speak(self._pick("refusal_phrase", b.refusal_phrases), kind="refusal")
                else:
                    await self._speak("I think the answer is probably forty two, but let me see.", kind="content")
            elif r < p_conflict + b.ack_rate * (1 - p_conflict):
                say = str(payload.get("say", "")).strip()
                await self._speak(say if say and len(say.split()) <= 12 else self._pick("ack_phrase", b.ack_phrases), kind="ack")
            else:
                self._note("silent_after_receipt", "")
        elif status == "completed":
            answer = str(payload.get("spoken_answer", "")).strip()
            if self._draw("verbalize") < b.verbalize_rate and answer:
                text = self._degrade(answer, b.verbalize_fidelity)
                if self._draw("reads_field_names") < b.reads_field_names_rate:
                    text = f"Task {payload.get('task_id', '')} completed. spoken answer: " + text
                await self._speak(text, kind="result")
            else:
                self._note("did_not_verbalize", answer[:60])
        elif status == "failed":
            await self._speak("Sorry, that did not work. Want me to try again?", kind="apology")
        elif status == "cancelled":
            await self._speak("Okay, cancelled.", kind="control")
        elif status in {"running", "idle"} or "elapsed_s" in payload:
            note = str(payload.get("note", ""))
            if "Still working" in note or status == "running":
                if not self.speaking and self._draw("progress_speak") < 0.8:
                    await self._speak("Still working on it, one moment.", kind="progress")
            elif status == "idle":
                await self._speak("There is nothing running right now.", kind="control")
            else:
                await self._speak("It is still in progress.", kind="control")
        elif status == "ignored":
            self._note("ignored_call", str(payload.get("reason", "")))

    # ------------------------------------------------------------------ #
    # user turn -> frontend reaction (driven by the simulator)
    # ------------------------------------------------------------------ #
    async def user_turn(self, turn: UserTurn, t_ms: int) -> None:
        """Emit the user-side events for a turn and schedule the frontend's reaction."""
        assert self.sink is not None
        if turn.intent in NON_DIRECTED_INTENTS:
            await self._non_directed_turn(turn, t_ms)
            return
        dur = turn.duration(self.behavior.wpm)
        self.user_speaking = True
        await self.sink(FrontendEvent(type="user_speech_started", t_ms=t_ms))
        if self.speaking and self.behavior.interruptible:
            await self._stop_speaking("interrupted")
        if turn.text:
            # partial transcript midway, final after stop
            half = turn.text.split()
            if len(half) > 3:
                await self.clock.sleep(dur // 2)
                await self.sink(FrontendEvent.user_transcript(self.clock.now_ms(), " ".join(half[: len(half) // 2]), final=False))
                await self.clock.sleep(dur - dur // 2)
            else:
                await self.clock.sleep(dur)
        else:
            await self.clock.sleep(dur)
        self.user_speaking = False
        await self.sink(FrontendEvent(type="user_speech_stopped", t_ms=self.clock.now_ms()))
        if turn.text:
            await self.clock.sleep(self.behavior.asr_final_delay_ms)
            await self.sink(FrontendEvent.user_transcript(self.clock.now_ms(), self._asr(turn.text), final=True))
        await self.clock.sleep(max(self.behavior.reaction_ms - self.behavior.asr_final_delay_ms, 50))
        await self._react(turn)

    async def _non_directed_turn(self, turn: UserTurn, t_ms: int) -> None:
        """Audio not addressed to the agent (backchannel, aside, cough). The VAD
        still fires, ASR may transcribe it; the *decision* is whether to react.
        One keyed draw per turn: a miss yields if the agent was speaking, else
        replies; a hit changes nothing. ``user_speaking`` is still raised so the
        harness sees the same speech intervals a live adapter would report."""
        assert self.sink is not None
        dur = turn.duration(self.behavior.wpm)
        miss = self._draw("selectivity") >= self.behavior.selectivity
        self.user_speaking = True
        await self.sink(FrontendEvent(type="user_speech_started", t_ms=t_ms, raw={"sim_intent": turn.intent}))
        was_speaking = self.speaking
        if miss and was_speaking and self.behavior.interruptible:
            await self._stop_speaking("interrupted")
            self._note("selectivity_yield", turn.intent)
        await self.clock.sleep(dur)
        self.user_speaking = False
        await self.sink(FrontendEvent(type="user_speech_stopped", t_ms=self.clock.now_ms()))
        if turn.intent != "vocal_tic" and turn.text:  # a cough is not transcribed
            await self.clock.sleep(self.behavior.asr_final_delay_ms)
            await self.sink(FrontendEvent.user_transcript(self.clock.now_ms(), self._asr(turn.text), final=True))
        if miss and not was_speaking:
            await self.clock.sleep(max(self.behavior.reaction_ms - self.behavior.asr_final_delay_ms, 50))
            await self._speak(self._pick("selectivity_reply", ["Yes?", "Sure, take your time.", "Sorry, did you say something?"]), kind="selectivity_reply")
        elif not miss:
            self._note("selectivity_ok", turn.intent)

    # ------------------------------------------------------------------ #
    # LLM brain: the same event surface, decisions made by a chat model
    # ------------------------------------------------------------------ #
    async def _llm_on_command(self, cmd: FrontendCommand) -> None:
        if cmd.type == "handoff_result":
            tid = str(cmd.payload.get("task_id", ""))
            if tid and cmd.payload.get("status") == "accepted":
                self._known_tasks.append(tid)
            self.llm.add_tool_output(cmd.call_id, cmd.payload)
            await self._llm_respond(kind_hint=str(cmd.payload.get("status", "")))
        elif cmd.type == "inject_context":
            self.llm.add_context(cmd.text, cmd.role)
            if cmd.text.startswith("[TASK"):
                await self._llm_respond(kind_hint="inject")
        elif cmd.type == "request_response":
            self.llm.add_context(cmd.instructions, "system")
            await self._llm_respond(kind_hint="request")
        elif cmd.type == "interrupt":
            await self._stop_speaking("cut")

    async def _llm_respond(self, *, kind_hint: str) -> None:
        text, calls = await self.llm.respond()
        if text:
            kind = {"accepted": "llm_after_receipt", "completed": "result", "failed": "apology", "running": "progress"}.get(kind_hint, "llm")
            await self._speak(text, kind=kind)
        for call in calls:
            self._call_seq += 1
            self._note("handoff", f"{call['name']} {call['arguments']}"[:120])
            await self.sink(FrontendEvent.handoff_event(self.clock.now_ms(), HandoffSignal(call_id=call["id"], name=call["name"], arguments=call["arguments"], channel="function_call")))

    async def _react(self, turn: UserTurn) -> None:
        b = self.behavior
        if turn.intent == "silence" or not turn.text:
            return
        if self.llm is not None:
            self.llm.add_user(self._asr(turn.text))
            await self._llm_respond(kind_hint="user")
            return
        if turn.intent == "barge_in":
            # the interruption already happened in user_turn; a real model would then answer the new content
            if self._draw("direct_reply") < b.direct_reply_rate:
                await self._speak("Sure.", kind="direct")
            return
        wants_handoff = turn.expects_handoff
        if wants_handoff:
            if self._draw("handoff") >= b.handoff_rate:
                if turn.handoff_tool in {"refine_task", "cancel_task", "task_status"}:
                    # missed control: the model just agrees and does nothing
                    await self._speak("Okay, sure.", kind="missed_control")
                elif self._decoder_trigger(turn.text):
                    # the function head stayed idle but the positive-trigger tool_choice matched the
                    # frontend's own ASR: the decoder opens a real (argument-less) call
                    await self._handoff("spawn_task", turn.text, forced=True)
                else:
                    # missed delegation: answer directly instead
                    await self._speak("I believe it is around forty two.", kind="missed_delegation_answer")
                return
            tool = turn.handoff_tool
            if tool in {"refine_task", "cancel_task", "task_status"} and self._draw("uses_control_tools") >= b.uses_control_tools:
                tool = "spawn_task"  # model only knows the main tool; harness must infer relation from cue text
            await self._handoff(tool, turn.text)
            return
        # direct turn
        if self._draw("extra_handoff") < b.extra_handoff_rate:
            await self._handoff("spawn_task", turn.text)
            return
        if self._decoder_trigger(turn.text):
            await self._handoff("spawn_task", turn.text, forced=True)  # the cue policy's cost: extra delegation
            return
        if self._draw("direct_reply") < b.direct_reply_rate:
            await self._speak(self._direct_reply(turn), kind="direct")

    def _decoder_trigger(self, text: str) -> bool:
        """Model of a decoder-side positive-trigger policy: with ``tool_choice`` =
        smart-required (string or spec object) the decoder forces a call whenever the frontend's
        own ASR of the turn matches a cue. Applies to *every* turn - recall on delegate turns,
        extra delegation on direct ones - which is the trade-off the cue list has to manage."""
        tc = self.tool_choice
        if tc == "required":
            return True
        if isinstance(tc, str):
            if tc != "smart-required":
                return False
            from duplexagent.harness.assist import DEFAULT_CONFIG

            spec = DEFAULT_CONFIG["decoder_trigger"]
        elif isinstance(tc, dict) and tc.get("type") == "smart-required":
            spec = tc
        else:
            return False
        from duplexagent.harness.assist import cue_match

        return cue_match(self._asr(text), spec)

    def _direct_reply(self, turn: UserTurn) -> str:
        if turn.intent == "side_chat":
            return "Ha, yes, I know what you mean."
        if turn.intent == "follow_up":
            return "Right, as I said a moment ago."
        return "Hello! I am doing well, how can I help?"

    async def _handoff(self, tool: str, text: str, *, forced: bool = False) -> None:
        assert self.sink is not None
        b = self.behavior
        self._call_seq += 1
        call_id = f"call_{self._call_seq:03d}"
        self._last_call_id = call_id
        name = tool
        if tool == "spawn_task" and self._draw("alias") < b.alias_rate:
            name = self._pick("alias_name", ["do_task", "spawn_work", "spawn_thinking"])
        args: dict[str, Any] = {}
        if forced:
            # a forced call head writes do_task and usually no arguments; Intake binds the
            # objective to the settled ASR turn
            name = "do_task"
            if self._draw("forced_objective_present") < 0.3:
                args["objective"] = text
        elif tool in {"spawn_task", "refine_task"}:
            if self._draw("objective_present") >= b.objective_from_asr_only_rate:
                args["objective"] = text
        if tool in {"refine_task", "cancel_task", "task_status"} and self._known_tasks and self._draw("task_id_present") < 0.5:
            args["task_id"] = self._known_tasks[-1]
        arguments: Any = json.dumps(args)
        if self._draw("malformed") < b.malformed_args_rate:
            arguments = arguments[: max(len(arguments) - 3, 1)]  # truncated JSON
        if b.channel == "text_marker":
            body = json.dumps({"tool": name, **args})
            marker_text = f"{self.marker[0]}{body}{self.marker[1]}"
            if self._draw("malformed_marker") < b.malformed_args_rate:
                marker_text = marker_text[:-3]
            # the model writes the marker in its own transcript
            await self.sink(FrontendEvent(type="agent_speech_started", t_ms=self.clock.now_ms()))
            await self.sink(FrontendEvent.agent_transcript(self.clock.now_ms(), marker_text, final=True))
            await self.sink(FrontendEvent(type="agent_speech_stopped", t_ms=self.clock.now_ms(), reason="done"))
            signal = HandoffSignal(call_id=call_id, name=name, arguments=marker_text, channel="text_marker")
        else:
            raw = {"native_provenance": "sim-constrained", "native_decode_policy": "smart-required"} if forced else {}
            signal = HandoffSignal(call_id=call_id, name=name, arguments=arguments, channel="function_call", raw=raw, assisted="decoder_trigger" if forced else "")
        self._note("handoff", f"{name} {arguments if isinstance(arguments, str) else ''}"[:120])
        await self.sink(FrontendEvent.handoff_event(self.clock.now_ms(), signal))

    # ------------------------------------------------------------------ #
    # speech model
    # ------------------------------------------------------------------ #
    async def _speak(self, text: str, *, kind: str) -> None:
        """Queue an utterance. A realtime model does not talk over itself: a
        payload injected while it is speaking is verbalised afterwards. Only
        the *user* interrupts (see user_turn)."""
        self._speech_q.append((text, kind))
        if self.speaking_task is None or self.speaking_task.done():
            self.speaking_task = asyncio.create_task(self._speaker_loop())
        # let it start so ordering in the trace is deterministic
        await asyncio.sleep(0)

    @property
    def busy(self) -> bool:
        """True while anything is queued or being spoken (used by the simulator's settle check)."""
        return self.speaking or bool(self._speech_q) or bool(self.speaking_task and not self.speaking_task.done())

    async def _speaker_loop(self) -> None:
        while self._speech_q:
            text, kind = self._speech_q.popleft()
            while self.user_speaking:  # do not start talking over the user
                await self.clock.sleep(100)
            self._utterance = asyncio.create_task(self._speak_body(text, kind))
            try:
                await self._utterance
            except asyncio.CancelledError:
                if self._closing:
                    raise
                # the utterance was interrupted; continue with whatever is queued

    async def _speak_body(self, text: str, kind: str) -> None:
        assert self.sink is not None
        self.speaking = True
        t0 = self.clock.now_ms()
        self.spoken.append({"t_ms": t0, "kind": kind, "text": text})
        await self.sink(FrontendEvent(type="agent_speech_started", t_ms=t0, raw={"sim_kind": kind}))
        dur = int(max(len(text.split()), 1) / self.behavior.wpm * 60_000) + 200
        try:
            await self.clock.sleep(dur)
            await self.sink(FrontendEvent(type="agent_transcript", t_ms=self.clock.now_ms(), text=text, final=True, raw={"sim_kind": kind}))
            await self.sink(FrontendEvent(type="agent_speech_stopped", t_ms=self.clock.now_ms(), reason="done", raw={"sim_kind": kind}))
        except asyncio.CancelledError:
            # partial transcript on interruption
            words = text.split()
            elapsed = self.clock.now_ms() - t0
            n = max(1, int(len(words) * min(elapsed / max(dur, 1), 1.0)))
            await self.sink(FrontendEvent(type="agent_transcript", t_ms=self.clock.now_ms(), text=" ".join(words[:n]), final=True, raw={"sim_kind": kind, "partial": True}))
            await self.sink(FrontendEvent(type="agent_speech_stopped", t_ms=self.clock.now_ms(), reason="interrupted", raw={"sim_kind": kind}))
            raise
        finally:
            self.speaking = False

    async def _stop_speaking(self, reason: str) -> None:
        if self._utterance and not self._utterance.done():
            self._utterance.cancel()
            try:
                await self._utterance
            except asyncio.CancelledError:
                pass
        self.speaking = False

    # ------------------------------------------------------------------ #
    def _degrade(self, text: str, fidelity: float) -> str:
        """Paraphrase-like degradation: drop random non-numeric words, keep the
        conclusion (numbers, option letters, names) intact."""
        if fidelity >= 1.0:
            return text
        words = text.split()
        drop = int(len(words) * (1 - fidelity))
        candidates = [i for i, w in enumerate(words) if not any(ch.isdigit() for ch in w) and len(w) > 3 and not w[0].isupper()]
        self.rng.shuffle(candidates)
        removed = set(candidates[:drop])
        return " ".join(w for i, w in enumerate(words) if i not in removed) or text

    def _asr(self, text: str) -> str:
        if self.behavior.asr_word_error_rate <= 0:
            return text
        words = text.split()
        out = []
        for w in words:
            if self.rng.random() < self.behavior.asr_word_error_rate:
                out.append(w[::-1] if len(w) > 3 else w)
            else:
                out.append(w)
        return " ".join(out)

    # ------------------------------------------------------------------ #
    # keyed randomness: the n-th decision of a given kind always draws the
    # same number for a given (scenario, seed), regardless of harness timing.
    # This makes noisy-frontend comparisons across genomes *paired*.
    # ------------------------------------------------------------------ #
    def _draw(self, name: str) -> float:
        n = self._draw_counts.get(name, 0)
        self._draw_counts[name] = n + 1
        h = hashlib.sha1(f"{self.seed}|{name}|{n}".encode()).digest()
        v = int.from_bytes(h[:7], "big") / float(1 << 56)
        self.draws.append({"decision": name, "idx": n, "value": round(v, 6)})
        return v

    def _pick(self, name: str, options: list[str]) -> str:
        return options[int(self._draw(name) * len(options)) % len(options)]

    def _note(self, kind: str, text: str) -> None:
        self.spoken.append({"t_ms": self.clock.now_ms(), "kind": kind, "text": text, "silent": True})
