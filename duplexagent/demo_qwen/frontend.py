"""The demo's frontend: a realtime speech model (Qwen by default), fed by a browser instead of a wav driver.

A thin specialisation of the protocol adapter (``frontends/realtime.py``, any dialect in
``frontends/providers.py``). Everything protocol-level stays there; this class adds what a
live browser session needs:

* audio passthrough: the browser captures at the provider's input rate (16 kHz on Qwen) and
  plays its output rate (24 kHz), so nothing is resampled on the server (the RSI live stack
  drives 24 kHz wavs and resamples; the demo avoids that hop);
* a wire-level tap (``on_wire``) so the session can react to *raw* events the harness does
  not model: ``input_audio_buffer.speech_started`` (barge-in: flush the browser's playback
  queue and cancel the response) and a cancelled ``response.done``;
* text turns and demo speech requests routed through the adapter's ``response.create``
  queue (DashScope rejects a request while the user speaks or a response is open);
* a ``closed`` event and ``close_reason``, so the bridge can renew the session when the
  provider drops it (DashScope closes a session that produced no response for a while).
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Callable

from duplexagent.core.events import FrontendCommand, FrontendEvent
from duplexagent.demo_qwen.config import DemoQwenConfig
from duplexagent.demo_qwen.tools import DEMO_ENV_TOOLS
from duplexagent.frontends.realtime import RealtimeFrontend

WireTap = Callable[[str, dict[str, Any]], None]


class QwenDemoFrontend(RealtimeFrontend):
    def __init__(self, cfg: DemoQwenConfig, clock: Any | None = None) -> None:
        super().__init__(
            dialect=cfg.interaction(),
            url=cfg.speech_url(),
            api_key=cfg.speech_key(),
            model=cfg.realtime_model,
            voice=cfg.realtime_voice,
            clock=clock,
            audio_rate=cfg.browser_in_rate,
        )
        self._redact = cfg.redact
        self.on_wire: WireTap | None = None
        self.closed = asyncio.Event()
        self.close_reason = ""
        self.n_audio_out_bytes = 0
        self.n_barge_ins = 0
        self.last_error = ""

    async def _apply_configure(self, cmd: FrontendCommand) -> None:
        """Attach the demo's environment tools next to the genome's handoff tools."""
        have = {t.get("name") for t in cmd.tools}
        extra = [dict(t) for t in DEMO_ENV_TOOLS if t["name"] not in have]
        if extra:
            cmd = cmd.model_copy(update={"tools": list(cmd.tools) + extra})
        await super()._apply_configure(cmd)

    # -- browser -> model -----------------------------------------------------------------
    async def send_text(self, text: str) -> None:
        """Typed turn. The base class fires ``response.create`` directly; DashScope rejects that
        while a response is open, so go through the deferral queue instead."""
        await self._emit({"type": "conversation.item.create", "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}})
        await self._request_response({"type": "response.create"})

    async def request_speech(self, instructions: str, *, cue: str = "") -> None:
        """Demo-level speech request outside the harness (greeting). Tools disabled: a greeting
        must never turn into a delegation. DashScope refuses ``response.create`` on a conversation
        with no user message ("conversation has no messages or no user message"), so a
        bracketed user-role cue is written first when ``cue`` is given."""
        if cue:
            await self._emit({"type": "conversation.item.create", "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": cue}]}})
        await self._request_response({"type": "response.create", "response": {"instructions": instructions, "tool_choice": "none"}})

    async def return_env_result(self, call_id: str, output: str, *, instructions: str, speak: bool = True) -> None:
        """function_call_output + speak. An environment function (weather) or a ``perform``
        call is answered on the speech model instead of opening a worker task."""
        await self._emit({"type": "conversation.item.create", "item": {"type": "function_call_output", "call_id": call_id, "output": output}})
        if not speak or self._user_speaking:
            return
        await self._request_response({"type": "response.create", "response": {"tool_choice": "none", "instructions": instructions}})

    async def cancel_response(self) -> bool:
        """Barge-in / stop button: cancel the open response, if any. Returns whether one was sent."""
        if self._ws is None or not self._response_active:
            return False
        await self._emit({"type": "response.cancel"})
        return True

    # -- model -> browser -----------------------------------------------------------------
    def translate(self, ev: dict[str, Any], t_ms: int) -> list[FrontendEvent]:
        typ = str(ev.get("type") or "")
        if typ in {"response.output_audio.delta", "response.audio.delta"} and ev.get("delta"):
            self.n_audio_out_bytes += len(ev["delta"]) * 3 // 4  # base64 -> bytes
        rejected_create = False
        if typ == "error":
            err = ev.get("error") or ev
            msg = str(err.get("message") if isinstance(err, dict) else err)
            self.last_error = msg[:200]
            # a response.create the server refused for a reason other than timing (e.g. an empty
            # conversation) was never opened: the adapter's optimistic "active" flag must not stay
            # set, or every later request would be deferred until its 20 s stale timeout
            rejected_create = isinstance(err, dict) and err.get("param") == "response.create" and "user is speaking" not in msg and "in progress" not in msg
        out = super().translate(ev, t_ms)
        # DashScope streams the user's words on ``…transcription.text`` (full snapshot), not
        # only ``…delta``. The generic adapter does not map that event, so the UI only saw
        # ``completed`` — after the model had already started talking.
        if typ in {"conversation.item.input_audio_transcription.text", "input_audio_transcription.text"}:
            text = str(ev.get("text") or ev.get("transcript") or ev.get("stash") or ev.get("delta") or "").strip()
            if text:
                self._user_text = [text]
                out.append(FrontendEvent.user_transcript(t_ms, text, final=False))
        if rejected_create:
            self._response_active = False
            self._last_response_create = None
        if self.on_wire is not None:
            try:
                self.on_wire(typ, ev)
            except Exception:  # a UI hook must never break the event stream
                pass
        return out

    async def events(self) -> AsyncIterator[FrontendEvent]:
        """The adapter's stream, plus a close reason and the ``closed`` flag when it ends.

        The adapter flushes deferred ``response.create`` requests only when a wire event arrives;
        a live browser session can be silent for long stretches (mic frames produce no events), so
        a small ticker flushes them on a timer too."""
        ticker = asyncio.create_task(self._flush_ticker(), name="qdemo:flush")
        try:
            async for ev in super().events():
                yield ev
            self.close_reason = self.last_error or "closed_by_server"
        except asyncio.CancelledError:
            self.close_reason = "cancelled"
            raise
        except Exception as exc:  # websockets.ConnectionClosed and friends
            self.close_reason = self._redact(f"{type(exc).__name__}: {str(exc)[:160]}" + (f" | {self.last_error}" if self.last_error else ""))
        finally:
            ticker.cancel()
            self.closed.set()

    async def _flush_ticker(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            if self._pending_responses and self._ws is not None:
                try:
                    await self._flush_pending_response()
                except Exception:
                    return

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self.closed.is_set()


__all__ = ["QwenDemoFrontend"]
