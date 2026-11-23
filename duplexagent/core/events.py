"""Typed event protocol between any interaction-model frontend and the harness.

The harness never touches audio. It sees a time-aligned stream of
``FrontendEvent`` and answers with ``FrontendCommand``. Every adapter
(the realtime APIs and the simulator) translates its
wire format into these two types, so the harness modules, the scorer and the
RSI loop are frontend-agnostic.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

# --------------------------------------------------------------------------- #
# Frontend -> Harness
# --------------------------------------------------------------------------- #

FrontendEventType = Literal[
    # user side
    "user_speech_started",
    "user_speech_stopped",
    "user_transcript",  # payload: text, final
    # agent side (the frontend's own speech)
    "agent_speech_started",
    "agent_transcript",  # payload: text, final
    "agent_speech_stopped",  # payload: reason = done | completed | interrupted | cut
    "agent_response_done",  # payload: reason = the response status (completed | cancelled | ...); realtime dialects only
    # delegation signal emitted by the frontend itself
    "agent_handoff",  # payload: HandoffSignal
    "agent_handoff_partial",  # payload: HandoffSignal with the arguments streamed so far (call started, not done)
    # session lifecycle
    "session_ready",
    "session_error",
    "context_reset",  # frontend dropped its own context (minute-scale models)
    "tick",  # periodic clock tick, lets timing policies run without traffic
]


class HandoffSignal(BaseModel):
    """The frontend-initiated delegation signal, channel-agnostic.

    ``channel`` records how the frontend expressed it. Only frontend-emitted
    signals may start a task; the harness never manufactures one from user ASR.
    ``assist_promise`` is the one derived form: the frontend *said* it would act
    (its own final transcript) and opened no call; the Assist module, when the RSI
    loop has unlocked and enabled it, completes that spoken commitment into a signal.
    ``assisted`` marks any signal Assist completed (also a streamed call whose
    ``.done`` never came, which keeps ``channel="function_call"`` since the slot is real),
    or - ``decoder_trigger`` - a real call the frontend's decoder opened because of the
    positive-trigger ``tool_choice`` Assist configured (the frontend reports the provenance).
    """

    call_id: str
    name: str = ""
    arguments: Any = None
    channel: Literal["function_call", "text_marker", "structured_text", "assist_promise"] = "function_call"
    raw: dict[str, Any] = Field(default_factory=dict)
    assisted: str = ""  # "" | "decoder_trigger" | "partial_call" | "promise"


class FrontendEvent(BaseModel):
    type: FrontendEventType
    t_ms: int
    text: str = ""
    final: bool = True
    reason: str = ""
    handoff: HandoffSignal | None = None
    raw: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def user_transcript(cls, t_ms: int, text: str, final: bool = True) -> "FrontendEvent":
        return cls(type="user_transcript", t_ms=t_ms, text=text, final=final)

    @classmethod
    def agent_transcript(cls, t_ms: int, text: str, final: bool = True) -> "FrontendEvent":
        return cls(type="agent_transcript", t_ms=t_ms, text=text, final=final)

    @classmethod
    def handoff_event(cls, t_ms: int, signal: HandoffSignal) -> "FrontendEvent":
        return cls(type="agent_handoff", t_ms=t_ms, handoff=signal)

    @classmethod
    def handoff_partial(cls, t_ms: int, signal: HandoffSignal) -> "FrontendEvent":
        return cls(type="agent_handoff_partial", t_ms=t_ms, handoff=signal)


# --------------------------------------------------------------------------- #
# Harness -> Frontend
# --------------------------------------------------------------------------- #

FrontendCommandType = Literal[
    "configure",  # instructions, tools, tool_choice
    "handoff_result",  # call_id, payload   (function_call_output or text-injected equivalent)
    "inject_context",  # text, role          (mid-session context for the frontend)
    "request_response",  # instructions      (ask the frontend to speak now)
    "interrupt",  # stop current agent speech
]


class FrontendCommand(BaseModel):
    type: FrontendCommandType
    t_ms: int = 0
    call_id: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    text: str = ""
    role: Literal["system", "tool", "developer"] = "tool"
    instructions: str = ""
    tools: list[dict[str, Any]] = Field(default_factory=list)
    # "auto" | "none" | "required" | "smart-required" | {"type": "smart-required", "cues": [...], ...}
    tool_choice: str | dict[str, Any] = "auto"
    # configure only: frontend session parameters the genome asks for (turn detection, voice, the
    # response the adapter requests after a tool output / result injection). Each adapter applies
    # the keys it understands from a fixed whitelist and traces the rest as rejected.
    session_params: dict[str, Any] = Field(default_factory=dict)
    # Which harness module issued it; kept for tracing / attribution.
    origin: str = ""

    @classmethod
    def configure(cls, instructions: str, tools: list[dict[str, Any]], tool_choice: str | dict[str, Any] = "auto", session_params: dict[str, Any] | None = None) -> "FrontendCommand":
        return cls(type="configure", instructions=instructions, tools=tools, tool_choice=tool_choice, session_params=dict(session_params or {}), origin="policy")

    @classmethod
    def handoff_result(cls, call_id: str, payload: dict[str, Any], origin: str) -> "FrontendCommand":
        return cls(type="handoff_result", call_id=call_id, payload=payload, origin=origin)

    @classmethod
    def request_response(cls, instructions: str, origin: str) -> "FrontendCommand":
        return cls(type="request_response", instructions=instructions, origin=origin)

    @classmethod
    def inject_context(cls, text: str, role: str, origin: str, instructions: str = "") -> "FrontendCommand":
        """``instructions``: for adapters that must ask the frontend to speak after an injection
        (realtime APIs), the instruction of that request; empty = the adapter's default."""
        return cls(type="inject_context", text=text, role=role, origin=origin, instructions=instructions)  # type: ignore[arg-type]
