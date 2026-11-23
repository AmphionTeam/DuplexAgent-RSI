"""Capability descriptor of an interaction-model frontend.

Harness modules consult this to choose *how* to express a decision (e.g.
function_call_output vs. text injection) without changing *what* they decide.
"""

from __future__ import annotations

from pydantic import BaseModel


class FrontendCapabilities(BaseModel):
    name: str
    # Delegation signal
    native_function_calls: bool = True  # emits structured function calls (realtime APIs)
    text_marker_handoff: bool = False  # emits a text marker in its own transcript instead of a call
    # Streams a function call incrementally (output_item.added / function_call_arguments.delta)
    # before the terminal `.done`; the Assist module can only complete a call it saw start.
    # A frontend that reports whole calls only (Gemini Live) has nothing for Assist to complete.
    tool_call_deltas: bool = False
    # `tool_choice` values the frontend honours in session.update. "smart-required" is the
    # positive-trigger policy of a runtime whose decoder honours it: the
    # frontend's *own decoder* opens a real function call when its own ASR of the user turn
    # matches a cue and its function head stayed idle. The call, its slot and the spoken
    # result are all the frontend's, so the six principles are untouched; the cue list is a
    # genome surface (assist/config.json) when `tool_choice_spec` is true.
    tool_choice_modes: tuple[str, ...] = ("auto", "none", "required")
    tool_choice_spec: bool = False  # accepts tool_choice as an object {"type": "smart-required", "cues": [...]}
    # Injection back into the frontend
    function_output_injection: bool = True  # accepts function_call_output items
    # Accepts several function_call_output items for one call (receipt, progress, result).
    # False = one slot per call: the frontend consumes the *first* output as the answer, so
    # interim receipts/progress must be expressed natively (e.g. the tool's ack_messages)
    # and only the terminal result may be sent.
    interim_tool_outputs: bool = True
    mid_session_context_injection: bool = False  # accepts a system/developer message mid-session
    # Where the *terminal result* of a task travels. "auto": the deliver module's rule (the call's
    # own slot when the frontend takes function outputs, else context injection). "inject_context":
    # the slot is single-use and the receipt already consumed it, so the result rides the context
    # channel (DashScope Qwen realtime: qwen-audio-agent's production path is a user-role
    # input_text item + response.create with tools disabled). Progress updates follow the same route.
    result_channel: str = "auto"
    response_request: bool = True  # accepts response.create with instructions
    # Observability
    user_transcript: bool = True
    agent_transcript: bool = True
    speech_boundaries: bool = True  # emits speech started/stopped
    # Constraints
    ascii_only: bool = False  # prompts and tool outputs must be ASCII
    max_tool_output_chars: int = 1200
    languages: tuple[str, ...] = ("en",)
    # Rough loop period; timing policies use it as a quantum
    tick_ms: int = 200

    @property
    def can_delegate(self) -> bool:
        return self.native_function_calls or self.text_marker_handoff

    @property
    def can_inject(self) -> bool:
        return self.function_output_injection or self.mid_session_context_injection

    @property
    def assist_channels(self) -> tuple[str, ...]:
        """Which Assist forms this frontend can carry: ``decoder_trigger`` needs a frontend
        whose decoder honours a positive-trigger ``tool_choice`` (the call and its slot are
        real); ``partial_call`` needs a streamed call (the slot is real, the result rides it);
        ``promise`` needs a context channel for the result because no slot was opened.
        Empty = Assist is inert on this frontend."""
        out: list[str] = []
        if "smart-required" in self.tool_choice_modes and self.native_function_calls:
            out.append("decoder_trigger")
        if self.tool_call_deltas and self.function_output_injection:
            out.append("partial_call")
        if self.mid_session_context_injection:
            out.append("promise")
        return tuple(out)


OPENAI_REALTIME = FrontendCapabilities(
    name="openai-realtime",
    native_function_calls=True,
    tool_call_deltas=True,
    function_output_injection=True,
    mid_session_context_injection=True,
    response_request=True,
    languages=("en", "zh", "*"),
)

# DashScope Qwen realtime (qwen-audio-3.0-realtime-*, qwen3.5-omni-*-realtime). Protocol details
# follow the qwen-audio-agent project (server/src/voice/providers/dashscope.mjs): 16 kHz pcm in,
# 24 kHz pcm out, smart_turn VAD, streamed function calls, user-role text injection mid-session.
# The call slot carries the receipt ("on it"); the result is injected as text and narrated with
# tools disabled, so Assist forms A (partial_call) and B (promise) both have a channel here.
QWEN_REALTIME = OPENAI_REALTIME.model_copy(update={"name": "qwen-realtime", "languages": ("en", "zh"), "result_channel": "inject_context", "tick_ms": 200})

# StepFun Realtime: the OpenAI beta dialect without per-response instructions. Results ride a
# user-role text item, as on Qwen.
STEPFUN_REALTIME = QWEN_REALTIME.model_copy(update={"name": "stepfun-realtime", "tool_choice_modes": ("auto",)})

# Gemini Live: whole function calls only (no argument deltas), one response per call, no
# tool_choice; mid-session text is accepted, so results are injected as text.
GEMINI_LIVE = FrontendCapabilities(
    name="gemini-live",
    native_function_calls=True,
    tool_call_deltas=False,
    tool_choice_modes=("auto",),
    function_output_injection=True,
    interim_tool_outputs=False,
    mid_session_context_injection=True,
    result_channel="inject_context",
    response_request=True,
    languages=("en", "zh"),
)

SIM = FrontendCapabilities(
    name="sim",
    native_function_calls=True,
    text_marker_handoff=True,
    tool_choice_modes=("auto", "none", "required", "smart-required"),  # SimFrontend models the cue policy
    tool_choice_spec=True,
    function_output_injection=True,
    mid_session_context_injection=True,
    response_request=True,
    languages=("en", "zh"),
)

REGISTRY = {c.name: c for c in (QWEN_REALTIME, OPENAI_REALTIME, STEPFUN_REALTIME, GEMINI_LIVE, SIM)}
