"""Adapter for realtime speech APIs (Qwen Realtime, OpenAI Realtime, StepFun Realtime, Gemini Live).

Qwen, OpenAI and StepFun speak the OpenAI realtime websocket protocol with small differences;
Gemini Live is translated to and from it by ``gemini_live.GeminiCodec``. Endpoints, models and
keys come from ``providers.PROVIDERS``.

* **Qwen** (``dialect="qwen"``): DashScope, bearer token, ``model`` as a query parameter,
  ``pcm`` 16 kHz in / 24 kHz out, smart_turn VAD (semantic_vad on the omni models).
  Mid-session text arrives as a user-role item.
* **OpenAI** (``dialect="openai"``). ``api="ga"`` (default; ``gpt-realtime`` and later):
  ``session.type = "realtime"``, audio settings nested under ``session.audio``,
  ``response.output_audio*`` event names. ``api="beta"``: the ``OpenAI-Beta: realtime=v1``
  header and the flat session shape. Select with the constructor or
  ``DUPLEXAGENT_OPENAI_REALTIME_API``. Inbound events of both are understood either way.
* **StepFun** (``dialect="stepfun"``): the beta session shape, ``pcm16`` 24 kHz, server_vad.
  No per-response ``instructions`` / ``tool_choice``: an instruction is sent as a user-role
  item and ``response.create`` carries only ``modalities``.
* **Gemini Live** (``dialect="gemini"``): API key in the URL, one ``setup`` message, no
  mid-session session update and no response cancel.

The adapter is the only place that knows the wire format. It emits ``FrontendEvent`` and
consumes ``FrontendCommand``; audio I/O is handled by the caller via :meth:`send_audio` /
:attr:`audio_out`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from typing import Any, AsyncIterator
from uuid import uuid4

from duplexagent.core.capabilities import FrontendCapabilities
from duplexagent.core.events import FrontendCommand, FrontendEvent, HandoffSignal
from duplexagent.frontends.gemini_live import GeminiCodec
from duplexagent.frontends.providers import PROVIDERS

try:  # optional at import time so the simulator works without websockets installed
    import websockets
except Exception:  # pragma: no cover
    websockets = None  # type: ignore[assignment]


def _cut_off(row: dict[str, Any]) -> bool:
    """A function call whose arguments stop mid-JSON: its response ended before the call did."""
    args = row.get("arguments")
    if not isinstance(args, str) or not args.strip():
        return False
    try:
        json.loads(args)
    except json.JSONDecodeError:
        return True
    return False


def ga_session(session: dict[str, Any], *, model: str, rate: int = 24000) -> dict[str, Any]:
    """The flat (beta-shaped) session this adapter builds, as the OpenAI GA interface wants it.

    GA nests audio settings: formats, input transcription and turn detection under
    ``audio.input``, the voice under ``audio.output``; ``modalities`` became
    ``output_modalities`` and the session declares ``type: "realtime"``. Everything the
    adapter does not relocate (instructions, tools, tool_choice, extra keys) passes through."""
    flat = dict(session)
    audio_in: dict[str, Any] = {"format": {"type": "audio/pcm", "rate": rate}}
    audio_out: dict[str, Any] = {"format": {"type": "audio/pcm", "rate": rate}}
    flat.pop("input_audio_format", None)
    flat.pop("output_audio_format", None)
    if "input_audio_transcription" in flat:
        audio_in["transcription"] = flat.pop("input_audio_transcription")
    if "turn_detection" in flat:
        audio_in["turn_detection"] = flat.pop("turn_detection")
    if "voice" in flat:
        audio_out["voice"] = flat.pop("voice")
    modalities = flat.pop("modalities", None)
    out_mod = [m for m in (modalities or ["audio"]) if m in ("audio", "text")]
    # GA speaks or writes, not both: audio output carries its own transcript
    out_mod = ["audio"] if "audio" in out_mod else ["text"]
    given = flat.pop("audio", None)
    if isinstance(given, dict):  # an ``extra_session`` already written in the GA shape wins
        audio_in.update(given.get("input") or {})
        audio_out.update(given.get("output") or {})
    return {"type": "realtime", "model": model, "output_modalities": out_mod, **flat, "audio": {"input": audio_in, "output": audio_out}}


class RealtimeFrontend:
    """Live adapter for OpenAI-realtime-style websockets."""

    def __init__(
        self,
        *,
        dialect: str = "qwen",
        url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        voice: str | None = None,
        capabilities: FrontendCapabilities | None = None,
        extra_session: dict[str, Any] | None = None,
        clock: Any | None = None,
        audio_rate: int = 24000,
        api: str | None = None,
    ) -> None:
        self.dialect = dialect
        # OpenAI only: "ga" (gpt-realtime) or "beta" (the preview interface)
        self.api = (api or os.environ.get("DUPLEXAGENT_OPENAI_REALTIME_API") or "ga").strip().lower()
        if self.api not in ("ga", "beta"):
            raise ValueError(f"OpenAI realtime api must be 'ga' or 'beta', got {self.api!r}")
        # Share the session's clock so frontend events and harness commands sit on one timeline
        # (the scorer compares their t_ms). Falls back to a private monotonic origin.
        self._clock = clock
        self.audio_rate = audio_rate
        provider = PROVIDERS.get(dialect)
        if provider is None:
            raise ValueError(f"unknown realtime dialect {dialect!r}; choose one of {', '.join(PROVIDERS)}")
        self.url = url or provider.endpoint()
        self.api_key = api_key if api_key is not None else provider.api_key()
        self.model = model or provider.model_id()
        self.capabilities = capabilities or provider.capabilities
        if dialect == "qwen" and voice is None:
            # DashScope defaults: the audio family uses `longanqian` with smart_turn VAD,
            # while the omni family uses `Ethan` with semantic_vad.
            voice = "Ethan" if "omni" in self.model else "longanqian"
        self._codec = GeminiCodec(model=self.model, voice=voice, in_rate=audio_rate) if dialect == "gemini" else None
        self.voice = voice
        self.extra_session = extra_session or {}
        self._ws: Any = None
        self._t0 = time.monotonic()
        self.audio_out: asyncio.Queue[bytes] = asyncio.Queue()
        self._pending_config: FrontendCommand | None = None
        self._agent_speaking = False
        self._agent_text: list[str] = []
        self._user_text: list[str] = []
        self._seen_calls: set[str] = set()
        self._calls: dict[str, tuple[str, Any]] = {}  # call_id -> (name, arguments)
        self._partial_args: dict[str, str] = {}  # call_id -> streamed arguments of a call not yet `.done`
        self._call_names: dict[str, str] = {}  # call_id / item id -> function name (seen on output_item.added)
        self._preamble: list[dict[str, Any]] = []  # wire frames read during connect (session.created)
        self._last_agent_audio_ms: int = -1
        self.n_audio_deltas = 0
        self.result_response_instructions = (
            "The previous message is the final result of work you delegated earlier, not a new user request. "
            "Tell the user the result in your own voice, in their language, in one to three spoken sentences, conclusion first. "
            "Say only what the result says: no code, no lists, no markdown, nothing you add yourself. Do not call tools."
        )
        self.result_response_tool_choice = "none"
        self.handoff_response: dict[str, Any] = {}  # response.create body after a tool output (Policy.session_params)
        self.rejected_session_params: list[str] = []
        self.sent: list[dict[str, Any]] = []  # outbound wire events (kept for tests / debugging)
        # Request-style APIs reject `response.create` while the user is speaking or another
        # response is in progress (DashScope: invalid_request_error / invalid_value). Hold the
        # request here and flush it once the line is free (on speech_stopped / response.done).
        self._response_active = False
        self._response_active_since = 0
        self._user_speaking = False
        self._pending_responses: list[dict[str, Any]] = []
        self._last_response_create: dict[str, Any] | None = None
        self.n_response_deferred = 0
        self._call_response: dict[str, str] = {}  # call_id -> the response that made the call
        self._answered: dict[tuple[str, str], str] = {}  # (response, tool) -> call whose output asked for speech
        self.n_response_coalesced = 0
        self._item_seq = 0  # items we added that a response should speak to
        self._covered_seq = 0  # the last of them a started response could already see
        self._awaiting_created = 0  # response.create sent, response.created not yet back
        self._covered_before = 0
        self._spoke = False  # the current response has said something
        # DashScope drops input audio that arrives while it applies the first session.update (1-4 s
        # with a long prompt), so the user's first words are held until it is acknowledged
        self._configured = False
        self._update_sent_ms: int | None = None
        self._held_audio: list[bytes] = []
        self.n_audio_held = 0

    # ------------------------------------------------------------------ #
    def now_ms(self) -> int:
        if self._clock is not None:
            return int(self._clock.now_ms())
        return int((time.monotonic() - self._t0) * 1000)

    async def connect(self) -> None:
        if websockets is None:
            raise RuntimeError("pip install websockets")
        url = self.url
        headers: dict[str, str] = {}
        if self.dialect == "gemini":
            url = f"{self.url}{'&' if '?' in self.url else '?'}key={self.api_key}"
        else:
            base = self.url.rstrip("/")
            url = f"{base}{'&' if '?' in base else '?'}model={self.model}"
            headers["Authorization"] = f"Bearer {self.api_key}"
            if self.dialect == "openai" and self.api == "beta":
                headers["OpenAI-Beta"] = "realtime=v1"
        kwargs: dict[str, Any] = {"max_size": 16 * 1024 * 1024, "open_timeout": 30}
        # websockets' keepalive (ping every 20 s, close 1011 after 20 s without a pong) killed about 12 % of
        # DashScope sessions mid-utterance in benchmark runs; the reference clients (Node ws) send no
        # pings. Tunable per deployment: DUPLEXAGENT_WS_PING_INTERVAL / _TIMEOUT in seconds, "0" = off.
        ping_interval = os.environ.get("DUPLEXAGENT_WS_PING_INTERVAL")
        if ping_interval is not None:
            kwargs["ping_interval"] = float(ping_interval) or None
        elif self.dialect == "qwen":
            kwargs["ping_interval"] = None  # measured: DashScope pauses up to ~50 s inside a response and then completes it
        ping_timeout = os.environ.get("DUPLEXAGENT_WS_PING_TIMEOUT")
        if ping_timeout is not None:
            kwargs["ping_timeout"] = float(ping_timeout) or None
        if headers:
            kwargs["additional_headers"] = headers
        # OpenAI and Gemini may need the HTTP proxy (geo). DashScope audio must
        # not use it: the proxy bunches a realtime stream and the speaker
        # stutters. None skips both the env proxy and the macOS system proxy.
        if self.dialect == "qwen":
            kwargs["proxy"] = None
        self._ws = await websockets.connect(url, **kwargs)
        if self._pending_config is not None:
            await self._apply_configure(self._pending_config)

    async def close(self) -> None:
        if self._ws is not None:
            await self._ws.close()
            self._ws = None

    # ------------------------------------------------------------------ #
    # harness -> frontend
    # ------------------------------------------------------------------ #
    async def send(self, cmd: FrontendCommand) -> None:
        if cmd.type == "configure":
            if self._ws is None:
                self._pending_config = cmd
                return
            await self._apply_configure(cmd)
        elif cmd.type == "handoff_result":
            item: dict[str, Any] = {"type": "function_call_output", "call_id": cmd.call_id, "output": json.dumps(cmd.payload, ensure_ascii=self.capabilities.ascii_only)}
            await self._emit({"type": "conversation.item.create", "item": item})
            # Qwen sometimes calls the same tool twice in one response ("task_status" x2). Each
            # output asking for speech made it answer twice; the first one's reply covers both.
            rid = self._call_response.get(cmd.call_id, "")
            key = (rid, self._calls.get(cmd.call_id, ("", None))[0])
            first = self._answered.setdefault(key, cmd.call_id) if rid else cmd.call_id
            if first != cmd.call_id:
                self.n_response_coalesced += 1
            else:
                # realtime APIs do not speak after a tool output unless asked
                ev: dict[str, Any] = {"type": "response.create"}
                if self.handoff_response:
                    ev["response"] = dict(self.handoff_response)  # Policy.session_params.handoff_response
                self._item_seq += 1
                # an acceptance receipt says "do not state the result"; a result that is
                # already waiting must not be merged with that instruction
                kind = "ack" if str((cmd.payload or {}).get("status") or "") == "accepted" else "tool"
                await self._request_response({**ev, "_item": self._item_seq, "_kind": kind})
        elif cmd.type == "inject_context":
            # DashScope and StepFun ignore system items mid-session, so mid-session text rides a
            # user-role input_text item followed by response.create with tools disabled so the
            # model narrates the result instead of re-delegating. OpenAI accepts system items.
            role = "user" if self.dialect in ("qwen", "stepfun") else ("system" if cmd.role in ("system", "developer") else "user")
            await self._emit(
                {
                    "type": "conversation.item.create",
                    "item": {"type": "message", "role": role, "content": [{"type": "input_text", "text": cmd.text}]},
                }
            )
            if cmd.origin in ("deliver", "conductor"):
                # narration request: the injecting module's own instruction wins (DeliveryPlan.speak_hint
                # / Conductor nudge), else Policy.session_params.result_response, else the default.
                # Drop an acceptance acknowledgement that has not been sent yet: merged with this
                # request, its "do not state the result" was what the model obeyed.
                self._drop_pending_kind("ack")
                self._item_seq += 1
                await self._request_response({"type": "response.create", "response": {"tool_choice": self.result_response_tool_choice, "instructions": cmd.instructions or self.result_response_instructions}, "_item": self._item_seq, "_kind": "result"})
        elif cmd.type == "request_response":
            await self._request_response({"type": "response.create", "response": {"instructions": cmd.instructions}})
        elif cmd.type == "interrupt":
            await self._emit({"type": "response.cancel"})

    @staticmethod
    def _wire_event(event: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in event.items() if k not in ("_item", "_kind")}

    def _drop_pending_kind(self, kind: str) -> None:
        kept = [e for e in self._pending_responses if e.get("_kind") != kind]
        self.n_response_coalesced += len(self._pending_responses) - len(kept)
        self._pending_responses = kept

    async def _request_response(self, event: dict[str, Any]) -> None:
        """Send ``response.create`` now if the line is free, else hold it until it is (qwen/openai)."""
        if self.dialect == "gemini":
            # Gemini answers a tool response on its own and has no response slot to wait for:
            # only an instruction is sent, as text
            await self._emit(self._wire_event(event))
            return
        if self._response_active or self._user_speaking:
            self._pending_responses.append(event)
            self.n_response_deferred += 1
            return
        event = self._wire_event(event)
        # the server takes events in order: this response sees every item sent before it
        self._covered_before, self._covered_seq = self._covered_seq, self._item_seq
        self._awaiting_created += 1
        self._last_response_create = event
        self._response_active = True  # optimistic; response.created confirms, response.done clears
        self._response_active_since = self.now_ms()
        if self.dialect == "stepfun":
            body = event.get("response") or {}
            if body.get("instructions"):
                await self._emit({"type": "conversation.item.create", "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": str(body["instructions"])}]}})
            event = {"type": "response.create", "response": {"modalities": ["text", "audio"]}}
        await self._emit(event)

    async def _flush_pending_response(self) -> None:
        if self._response_active and self.now_ms() - self._response_active_since > 20_000:
            self._response_active = False  # no response.done in 20 s: assume the server dropped it rather than block the queue forever
        covered = [e for e in self._pending_responses if e.get("_item") and int(e["_item"]) <= self._covered_seq]
        if covered:
            # a response started since (the server's own one after the user stopped) already saw
            # these items and spoke to them; asking again repeats the same update
            self._pending_responses = [e for e in self._pending_responses if e not in covered]
            self.n_response_coalesced += len(covered)
        if self._pending_responses and not self._response_active and not self._user_speaking and self._ws is not None:
            event = self._pending_responses.pop(0)
            if event.get("_item"):
                event = self._merge_item_responses(event)
            await self._request_response(event)

    def _merge_item_responses(self, event: dict[str, Any]) -> dict[str, Any]:
        """Queued speech requests for items already in the conversation (a tool output, an injected
        result) become one response: it sees them all. Two sent one after the other made Qwen say
        the same update twice (a result and a status reply landing together)."""
        same = [e for e in self._pending_responses if e.get("_item")]
        if not same:
            return event
        self._pending_responses = [e for e in self._pending_responses if not e.get("_item")]
        self.n_response_coalesced += len(same)
        bodies = [dict(e.get("response") or {}) for e in (event, *same)]
        merged: dict[str, Any] = {}
        for b in bodies:
            merged.update({k: v for k, v in b.items() if k not in ("instructions", "tool_choice")})
        texts = list(dict.fromkeys(str(b["instructions"]) for b in bodies if b.get("instructions")))
        if texts:
            merged["instructions"] = "\n".join(texts) + ("\nCover each of these once, in one natural reply." if len(texts) > 1 else "")
        # a tool output's reply may call again (follow-up work); only an all-result batch stays tool-free
        if all("tool_choice" in b for b in bodies):
            merged["tool_choice"] = bodies[-1]["tool_choice"]
        return {"type": "response.create", **({"response": merged} if merged else {})}

    async def _apply_configure(self, cmd: FrontendCommand) -> None:
        tool_choice: Any = cmd.tool_choice
        caps = self.capabilities
        if isinstance(tool_choice, dict):
            mode = str(tool_choice.get("type") or "auto")
            if not caps.tool_choice_spec:  # frontend takes only the plain string
                tool_choice = mode if mode in caps.tool_choice_modes else "auto"
        elif tool_choice not in caps.tool_choice_modes:
            tool_choice = "auto"
        session: dict[str, Any] = {"instructions": cmd.instructions, "tools": cmd.tools}
        if self.dialect in ("qwen", "openai"):
            session["tool_choice"] = tool_choice
        if self.dialect == "gemini":
            if self.voice:
                session["voice"] = self.voice
        elif self.dialect == "stepfun":
            session.update({"modalities": ["text", "audio"], "input_audio_format": "pcm16", "output_audio_format": "pcm16", "turn_detection": {"type": "server_vad"}})
            if self.voice:
                session["voice"] = self.voice
        elif self.dialect == "qwen":
            # DashScope realtime dialect: formats are "pcm" (16 kHz in / 24 kHz out),
            # user transcription is on by default, and VAD depends on the model family.
            session.update({"modalities": ["text", "audio"], "input_audio_format": "pcm", "output_audio_format": "pcm"})
            vad = os.environ.get("DUPLEXAGENT_QWEN_TURN_DETECTION") or ("semantic_vad" if "omni" in self.model else "smart_turn")
            session["turn_detection"] = {"type": vad}
            if self.voice:
                session["voice"] = self.voice
        else:
            session.update({"modalities": ["text", "audio"], "input_audio_format": "pcm16", "output_audio_format": "pcm16"})
            session["input_audio_transcription"] = {"model": "gpt-4o-mini-transcribe"}
            session["turn_detection"] = {"type": "server_vad"}
            if self.voice:
                session["voice"] = self.voice
        session.update(self.extra_session)
        self._apply_session_params(session, cmd.session_params)
        if self.dialect == "openai" and self.api == "ga":
            session = ga_session(session, model=self.model, rate=self.audio_rate)
        await self._emit({"type": "session.update", "session": session})
        if not self._configured:
            self._configured = True
            self._update_sent_ms = self.now_ms()

    # keys of Policy.session_params the realtime dialects honour (everything else is traced and dropped)
    _TURN_DETECTION_TYPES = {"qwen": ("server_vad", "smart_turn", "semantic_vad"), "openai": ("server_vad", "semantic_vad"), "stepfun": ("server_vad",), "gemini": ()}
    _TURN_DETECTION_KEYS = {"threshold": (int, float), "prefix_padding_ms": int, "silence_duration_ms": int, "eagerness": str, "create_response": bool, "interrupt_response": bool}
    _RESPONSE_KEYS = {"instructions": str, "tool_choice": str}

    def _apply_session_params(self, session: dict[str, Any], params: dict[str, Any]) -> None:
        """Whitelisted genome parameters -> session.update fields / adapter response settings.
        The genome cannot add arbitrary session keys: what it asks for is either understood here
        or recorded in ``rejected_session_params`` (the engine traces it)."""
        self.rejected_session_params: list[str] = []
        for key, val in (params or {}).items():
            if key == "turn_detection" and isinstance(val, dict):
                typ = str(val.get("type") or "")
                if typ not in self._TURN_DETECTION_TYPES.get(self.dialect, ()):
                    self.rejected_session_params.append(f"turn_detection.type={typ!r}")
                    continue
                td: dict[str, Any] = {"type": typ}
                for k, v in val.items():
                    if k == "type":
                        continue
                    want = self._TURN_DETECTION_KEYS.get(k)
                    ok = want is not None and (isinstance(v, bool) if want is bool else (isinstance(v, want) and not isinstance(v, bool)))
                    if ok:
                        td[k] = v
                    else:
                        self.rejected_session_params.append(f"turn_detection.{k}")
                session["turn_detection"] = td
            elif key == "voice" and isinstance(val, str) and val:
                session["voice"] = val
            elif key == "input_audio_transcription" and isinstance(val, dict) and self.dialect in ("qwen", "openai"):
                session["input_audio_transcription"] = {k: v for k, v in val.items() if isinstance(k, str) and isinstance(v, (str, int, float, bool))}
            elif key in ("handoff_response", "result_response") and isinstance(val, dict):
                clean = {k: v for k, v in val.items() if isinstance(self._RESPONSE_KEYS.get(k), type) and isinstance(v, self._RESPONSE_KEYS[k])}
                # a result narration may never be forced into a tool call (that is a re-delegation by construction)
                allowed_tc = ("auto", "none") if key == "result_response" else ("auto", "none", "required")
                if "tool_choice" in clean and clean["tool_choice"] not in allowed_tc:
                    self.rejected_session_params.append(f"{key}.tool_choice={clean.pop('tool_choice')!r}")
                if key == "result_response":
                    if clean.get("instructions"):
                        self.result_response_instructions = clean["instructions"]
                    if "tool_choice" in clean:
                        self.result_response_tool_choice = clean["tool_choice"]
                else:
                    self.handoff_response = clean
            else:
                self.rejected_session_params.append(key)

    _HOLD_AUDIO_MS = 6000

    def audio_backlog_ms(self) -> int:
        """Audio accepted but not yet on the wire. The live driver paces ``send_audio``, so this drains at frame rate."""
        return len(self._held_audio) * 80

    async def send_audio(self, pcm16: bytes) -> None:
        if self._update_sent_ms is not None and self.now_ms() - self._update_sent_ms >= self._HOLD_AUDIO_MS:
            self._update_sent_ms = None  # never acknowledged: stop waiting
        if self._update_sent_ms is not None:
            self._held_audio.append(pcm16)
            self.n_audio_held += 1
            return
        # one frame per call: dumping the backlog at once is not speech the server's VAD can hear
        self._held_audio.append(pcm16)
        chunk = self._held_audio.pop(0)
        await self._emit({"type": "input_audio_buffer.append", "audio": base64.b64encode(chunk).decode("ascii")})

    async def send_text(self, text: str) -> None:
        """Text turn (debugging / text-chat mode)."""
        await self._emit({"type": "conversation.item.create", "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}})
        await self._emit({"type": "response.create"})

    async def _emit(self, event: dict[str, Any]) -> None:
        if self._ws is None:
            raise RuntimeError("frontend not connected")
        event.setdefault("event_id", f"event_{uuid4().hex}")
        self.sent.append(event)
        if len(self.sent) > 500:
            del self.sent[:-500]
        for msg in self._codec.encode(event) if self._codec else [event]:
            await self._ws.send(json.dumps(msg, ensure_ascii=False))

    # ------------------------------------------------------------------ #
    # frontend -> harness
    # ------------------------------------------------------------------ #
    async def events(self) -> AsyncIterator[FrontendEvent]:
        assert self._ws is not None
        while self._preamble:
            for out in self._ingest(self._preamble.pop(0)):
                yield out
        async for raw in self._ws:
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            for out in self._ingest(ev):
                yield out
            await self._flush_pending_response()

    def _ingest(self, ev: dict[str, Any]) -> list[FrontendEvent]:
        if self._codec is None:
            return self.translate(ev, self.now_ms())
        return [out for wire in self._codec.decode(ev) for out in self.translate(wire, self.now_ms())]

    def translate(self, ev: dict[str, Any], t_ms: int) -> list[FrontendEvent]:
        """Wire event -> zero or more normalised events. Pure; unit-testable."""
        typ = str(ev.get("type") or "")
        out: list[FrontendEvent] = []
        if typ in {"input_audio_buffer.speech_started", "input.speech_started"}:
            self._user_speaking = True
            out.append(FrontendEvent(type="user_speech_started", t_ms=t_ms))
        elif typ in {"input_audio_buffer.speech_stopped", "input.speech_stopped"}:
            self._user_speaking = False
            out.append(FrontendEvent(type="user_speech_stopped", t_ms=t_ms))
        elif typ in {"conversation.item.input_audio_transcription.delta", "input_audio_transcription.delta"}:
            delta = str(ev.get("delta") or "")
            if delta:
                self._user_text.append(delta)
                out.append(FrontendEvent.user_transcript(t_ms, "".join(self._user_text), final=False))
        elif typ in {"conversation.item.input_audio_transcription.completed", "input_audio_transcription.completed"}:
            text = str(ev.get("transcript") or ev.get("text") or "".join(self._user_text))
            self._user_text.clear()
            if text.strip():
                out.append(FrontendEvent.user_transcript(t_ms, text.strip(), final=True))
        elif typ in {"response.created", "response.started"}:
            if typ == "response.created":
                if self._awaiting_created:
                    self._awaiting_created -= 1
                else:
                    self._covered_before, self._covered_seq = self._covered_seq, self._item_seq  # server-started (VAD): it sees what is there now
            self._response_active = True
            self._response_active_since = t_ms
            self._agent_text.clear()
            self._spoke = False
        elif typ in {"response.output_audio_transcript.delta", "response.audio_transcript.delta", "response.text.delta", "response.output_text.delta"}:
            delta = str(ev.get("delta") or "")
            if delta:
                if not self._agent_speaking:
                    self._agent_speaking = True
                    out.append(FrontendEvent(type="agent_speech_started", t_ms=t_ms))
                self._last_agent_audio_ms = t_ms
                self._spoke = True
                self._agent_text.append(delta)
                out.append(FrontendEvent.agent_transcript(t_ms, "".join(self._agent_text), final=False))
        elif typ in {"response.output_audio.delta", "response.audio.delta"}:
            self.n_audio_deltas += 1
            audio = ev.get("delta")
            pcm = b""
            if audio:
                try:
                    pcm = base64.b64decode(audio)
                    self.audio_out.put_nowait(pcm)
                except Exception:
                    pcm = b""
            if pcm:
                if not self._agent_speaking:
                    self._agent_speaking = True
                    out.append(FrontendEvent(type="agent_speech_started", t_ms=t_ms))
                self._last_agent_audio_ms = t_ms
        elif typ in {"response.output_audio_transcript.done", "response.audio_transcript.done", "response.text.done", "response.output_text.done"}:
            text = str(ev.get("transcript") or ev.get("text") or "".join(self._agent_text)).strip()
            if text:
                out.append(FrontendEvent.agent_transcript(t_ms, text, final=True))
        elif typ == "response.output_item.added" and isinstance(ev.get("item"), dict) and ev["item"].get("type") == "function_call":
            # a call has started streaming (OpenAI / Qwen / StepFun).
            # Surfaced as a partial handoff so Assist can complete it if `.done` never comes.
            item = ev["item"]
            cid = str(item.get("call_id") or item.get("id") or "")
            if cid and item.get("name"):
                self._call_names[cid] = str(item["name"])
                if item.get("id"):
                    self._call_names[str(item["id"])] = str(item["name"])
            if cid and cid not in self._seen_calls:
                self._partial_args[cid] = str(item.get("arguments") or "")
                out.append(FrontendEvent.handoff_partial(t_ms, HandoffSignal(call_id=cid, name=str(item.get("name") or ""), arguments=self._partial_args[cid], channel="function_call", raw={"type": typ})))
        elif typ == "response.function_call_arguments.delta":
            cid = str(ev.get("call_id") or ev.get("item_id") or "")
            if cid and cid not in self._seen_calls:
                self._partial_args[cid] = self._partial_args.get(cid, "") + str(ev.get("delta") or "")
                out.append(FrontendEvent.handoff_partial(t_ms, HandoffSignal(call_id=cid, name=str(ev.get("name") or ""), arguments=self._partial_args[cid], channel="function_call", raw={"type": typ})))
        elif typ == "response.function_call_arguments.done":
            cid = str(ev.get("call_id") or ev.get("item_id") or uuid4().hex[:8])
            self._partial_args.pop(cid, None)
            if ev.get("response_id"):
                self._call_response[cid] = str(ev["response_id"])
            raw: dict[str, Any] = {"type": typ}
            assisted = ""
            if ev.get("native_provenance"):
                # a runtime with decoder-side tool_choice: "constrained-native" = the decoder opened this call because of the
                # positive-trigger tool_choice (Assist); "auto-native" = the model's own choice
                raw["native_provenance"] = ev["native_provenance"]
                raw["native_decode_policy"] = str(ev.get("native_decode_policy") or "")[:40]
                if ev["native_provenance"] == "constrained-native":
                    assisted = "decoder_trigger"
            # the beta interface omits the name here; it was on the item when the call opened
            name = str(ev.get("name") or self._call_names.get(cid) or self._call_names.get(str(ev.get("item_id") or "")) or "")
            if name:
                out.append(FrontendEvent.handoff_event(t_ms, HandoffSignal(call_id=cid, name=name, arguments=ev.get("arguments"), channel="function_call", raw=raw, assisted=assisted)))
            # else: a nameless call cannot be parsed; response.output_item.done / response.done carry it whole
        elif typ == "response.output_item.done" and isinstance(ev.get("item"), dict) and ev["item"].get("type") == "function_call":
            item = ev["item"]
            cid = str(item.get("call_id") or item.get("id") or "")
            if cid:
                self._partial_args.pop(cid, None)
                if ev.get("response_id"):
                    self._call_response.setdefault(cid, str(ev["response_id"]))
                out.append(FrontendEvent.handoff_event(t_ms, HandoffSignal(call_id=cid, name=str(item.get("name") or self._call_names.get(cid) or ""), arguments=item.get("arguments"), channel="function_call", raw={"type": typ})))
        elif typ in {"response.done", "response.completed", "response.cancelled"}:
            self._response_active = False
            done_status = str(((ev.get("response") or {}).get("status")) or "").lower()
            if (typ == "response.cancelled" or done_status in {"cancelled", "canceled", "failed"}) and not self._spoke:
                self._covered_seq = self._covered_before  # cut before it said anything: nothing was covered
            if self._agent_speaking:
                self._agent_speaking = False
                # the response object says how the utterance ended: "completed" = the model ran to
                # the end of its own turn (the scorer does not count that as a yield), cancelled /
                # incomplete = cut by the user (barge-in) or by the server; unknown status -> "done"
                status = str(((ev.get("response") or {}).get("status")) or "").lower()
                if typ == "response.cancelled" or status in {"cancelled", "canceled", "incomplete", "interrupted"}:
                    reason = "interrupted"
                elif status == "completed":
                    reason = "completed"
                else:
                    reason = "done"
                out.append(FrontendEvent(type="agent_speech_stopped", t_ms=t_ms, reason=reason))
            status = str(((ev.get("response") or {}).get("status")) or ("cancelled" if typ == "response.cancelled" else "")).lower()
            if status:
                # the scorer pairs this row with the preceding stop to tell a completed turn from a cut one
                out.append(FrontendEvent(type="agent_response_done", t_ms=t_ms, reason=status))
            for row in ((ev.get("response") or {}).get("output") or []):
                if isinstance(row, dict) and row.get("type") == "function_call" and not row.get("_seen") and _cut_off(row):
                    # Observed on Qwen Realtime: a response interrupted by the user's next words
                    # emits truncated call arguments such as '{"objective": "in window 2'. Wait
                    # for the user's utterance to settle and complete the call from settled speech.
                    partial = str(row.get("arguments") or "")[:200]
                    out.append(FrontendEvent.handoff_event(t_ms, HandoffSignal(call_id=str(row.get("call_id") or row.get("id") or ""), name=str(row.get("name") or ""), arguments={}, channel="function_call", raw={"type": "response.done", "cut_off": True, "partial_arguments": partial, "status": status})))
                    continue
                if isinstance(row, dict) and row.get("type") == "function_call" and not row.get("_seen"):
                    # some dialects only report the call here
                    out.append(FrontendEvent.handoff_event(t_ms, HandoffSignal(call_id=str(row.get("call_id") or row.get("id") or ""), name=str(row.get("name") or ""), arguments=row.get("arguments"), channel="function_call", raw={"type": "response.done"})))
        elif typ in {"output_audio_buffer.cleared", "response.output_audio_buffer.cleared"}:
            if self._agent_speaking:
                self._agent_speaking = False
                out.append(FrontendEvent(type="agent_speech_stopped", t_ms=t_ms, reason="interrupted"))
        elif typ == "error":
            err = ev.get("error") or ev
            msg = str(err.get("message") or "") if isinstance(err, dict) else str(err)
            if isinstance(err, dict) and err.get("param") == "response.create" and self._last_response_create is not None and ("user is speaking" in msg or "in progress" in msg):
                # timing rejection (DashScope): the line was not free after all; the request is
                # not lost, it goes back to the front of the queue and is re-issued on the next
                # speech_stopped / response.done. The optimistic active flag is corrected here.
                self._response_active = "in progress" in msg
                self._user_speaking = "user is speaking" in msg or self._user_speaking
                self._pending_responses.insert(0, self._last_response_create)
                self._last_response_create = None
                self._awaiting_created = max(self._awaiting_created - 1, 0)
                self._covered_seq = self._covered_before
                self.n_response_deferred += 1
                out.append(FrontendEvent(type="session_error", t_ms=t_ms, text=json.dumps({**err, "deferred": True})[:400]))
            else:
                out.append(FrontendEvent(type="session_error", t_ms=t_ms, text=json.dumps(err)[:400]))
        elif typ in {"session.created", "session.updated"}:
            if typ == "session.updated":
                self._update_sent_ms = None
            out.append(FrontendEvent(type="session_ready", t_ms=t_ms))
        return self._dedupe_handoffs(out)

    def _dedupe_handoffs(self, events: list[FrontendEvent]) -> list[FrontendEvent]:
        """`response.function_call_arguments.done` and `response.done` can both
        report the same call; keep the first occurrence per call_id."""
        out: list[FrontendEvent] = []
        for e in events:
            if e.type == "agent_handoff" and e.handoff is not None:
                if e.handoff.call_id in self._seen_calls:
                    continue
                self._seen_calls.add(e.handoff.call_id)
                self._calls[e.handoff.call_id] = (e.handoff.name, e.handoff.arguments)
            out.append(e)
        return out
