"""One browser tab = one ``QwenDemoBridge`` holding the current ``QwenDemoSession``.

    browser mic (PCM16, provider input rate) -> QwenDemoFrontend -> HarnessSession (genome)
                                                     |                 |
    browser speaker (PCM16, provider output rate) <--+     text-model worker + demo tools

The browser never sees the speech API's protocol. It exchanges:
  binary frames   PCM16 mono: the provider's input rate in (20 ms frames; 16 kHz on Qwen),
                  its output rate out (24 kHz, paced model deltas)
  JSON frames     ``{"type": ..., "t_ms": ..., ...}``: every harness trace row (minus audio),
                  tool events from the tool executor, and demo session events
                  (``session.ready`` / ``session.renewing`` / ``session.renewed`` /
                  ``session.error`` / ``audio.clear`` / ``stage`` / ``pong`` / ``session.status``)

Design points, and why:

* No result-slot timeout and no context cap: a result rides a context injection at any
  time (``QWEN_REALTIME.result_channel``). The frontend is the only mouth. A late
  result is still delivered, and nothing else speaks it.
* Promises made without a call are the genome's **Assist** module (forms A/B), inside the
  harness, traced like every other decision.
* A result the frontend does not voice is handled by the genome's **Conductor**
  (``delivery_watch_ms`` + one nudge), not by session code.
* What *is* session code: barge-in (flush the browser's queue, cancel the response), and
  **renewal** - DashScope closes a session after a long silence or on a transport error;
  the bridge opens a new one behind the same browser connection (pre-emptively after
  ``idle_renew_s`` of quiet, otherwise when the old one fails), carries the harness
  Memory over (the worker keeps its context) and re-injects a recovery text so the
  frontend knows what was said before it forgot.
"""

from __future__ import annotations

import os
import asyncio
import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from duplexagent.backends import AgentBackend, RoutedBackend
from duplexagent.backends.agents.cli import agents_from_env
from duplexagent.backends.agents.windows import default_windows_path
from duplexagent.backends.openai_compat import OpenAICompatBackend
from duplexagent.core.clock import RealClock
from duplexagent.core.events import FrontendCommand
from duplexagent.core.session import HarnessSession
from duplexagent.core.trace import TraceLogger
from duplexagent.demo_qwen.config import DemoQwenConfig
from duplexagent.demo_qwen.frontend import QwenDemoFrontend
from duplexagent.demo_qwen.perform import ACTIONS, PERFORM_TOOL, clip_for, resolve_action
from duplexagent.demo_qwen.stage import REACTION_GAP_S, StagePacer, ask_jev, explain, stage_summary
from duplexagent.demo_qwen.tools import DEMO_ENV_TOOL_NAMES, QwenDemoTools, env_tools_openai
from duplexagent.harness import Harness, load_harness
from duplexagent.harness.textutil import parse_arguments

log = logging.getLogger("duplexagent.demo_qwen")

Send = Callable[[dict[str, Any]], Awaitable[None]]
SendAudio = Callable[[bytes], Awaitable[None]]

_DROP_KINDS = {"audio_delta", "agent_handoff_partial"}
_CJK = re.compile(r"[\u4e00-\u9fff]")
_TRIM_KEYS = {"instructions", "tools", "system_chars", "raw"}


class ForwardingTrace(TraceLogger):
    """TraceLogger that also pushes every row to an asyncio queue for the browser."""

    def __init__(self, path: Path | None, *, session_id: str, queue: "asyncio.Queue[dict[str, Any]]") -> None:
        super().__init__(path, session_id=session_id)
        self.queue = queue
        try:
            self._loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None

    def log(self, t_ms: int, stream: str, kind: str, **data: Any) -> dict[str, Any]:
        row = super().log(t_ms, stream, kind, **data)
        if kind in _DROP_KINDS:
            return row
        # Task rows are how the page learns cancel/replace. A burst of
        # transcripts must not drop them, or the card stays "running".
        keep = stream in {"task", "avatar", "jev"} or kind in {
            "user_transcript", "agent_transcript", "user_speech_started", "agent_speech_started", "barge_in",
        }
        if self.queue.qsize() > 80 and not keep:
            return row
        slim = {k: v for k, v in row.items() if k not in _TRIM_KEYS and k != "session_id"}
        if stream == "command" and kind == "configure":
            slim["n_tools"] = len(row.get("tools") or [])
            slim["instructions_chars"] = len(row.get("instructions") or "")
        item = {"type": "trace", **slim}
        loop = self._loop
        try:
            on_loop = loop is None or asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            self.queue.put_nowait(item)
        elif not loop.is_closed():
            # a decision asked from a worker thread writes its own trace row; an asyncio queue
            # must be fed from its loop, or a waiting reader is not woken
            loop.call_soon_threadsafe(self.queue.put_nowait, item)
        return row


class QwenDemoSession:
    """One DashScope session bound to one browser connection (the bridge may replace it)."""

    def __init__(
        self,
        cfg: DemoQwenConfig,
        harness: Harness,
        *,
        send: Send,
        send_audio: SendAudio,
        greet: bool = True,
        on_closed: Callable[[str], Awaitable[None]] | None = None,
        memory: Any | None = None,
        generation: int = 1,
    ) -> None:
        self.cfg = cfg
        self.harness = harness
        self.send = send
        self.send_audio = send_audio
        self.greet = greet
        self.on_closed = on_closed
        self.generation = generation
        self.id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        self.clock = RealClock()
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.frontend = QwenDemoFrontend(cfg, self.clock)
        self.frontend.on_wire = self._on_wire
        self.tools = QwenDemoTools(cfg, emit=self._emit_tool, session_id=self.id)
        llm = OpenAICompatBackend(
            base_url=cfg.live.backend_base_url,
            api_key=cfg.live.api_key(),
            model=cfg.live.backend_model,
            key_file=str(cfg.live.key_file),
            tool_executor=self.tools,
            extra_tools=env_tools_openai(),
            extra_headers={"HTTP-Referer": "https://github.com/duplexagent", "X-Title": "DuplexAgent demo (qwen)"},
            retries=1,
        )
        self.backend: Any = llm
        # Software work goes to a coding agent (worker/config.json `agent.enabled`) named by
        # DUPLEXAGENT_AGENT; without one the text model answers everything itself.
        if os.environ.get("DUPLEXAGENT_AGENT", "").strip().lower() not in ("", "off", "none", "0", "false"):
            agents = agents_from_env(log_dir=cfg.trace_root / "agent")
            if agents:
                self.backend = RoutedBackend(llm, AgentBackend(agents, workspace_root=cfg.workspace_root / "agent", windows=default_windows_path()))
        cfg.trace_root.mkdir(parents=True, exist_ok=True)
        self.trace = ForwardingTrace(cfg.trace_root / f"{self.id}.jsonl", session_id=f"demo_qwen:{self.id}", queue=self.events)
        self.session = HarnessSession(harness, self.frontend, self.backend, clock=self.clock, trace=self.trace)
        if memory is not None:
            # renewal: the harness remembers what the frontend forgot (worker context, Assist state)
            memory.user_speaking = False
            memory.agent_speaking = False
            self.session.memory = memory
            self.session.ctx.memory = memory
        self._tasks: list[asyncio.Task] = []
        self._closing = False
        self._closed_reported = False
        self._play_gen = 0
        self._barge_task: asyncio.Task | None = None
        self.stage = StagePacer()
        self.companion = False
        self._stage_tasks: set[asyncio.Task] = set()
        self.last_response_wall = time.monotonic()  # DashScope's idle clock: time since the last response
        self.n_audio_in = 0
        self.n_audio_out = 0
        self.audio_in_bytes = 0
        self.n_audio_clears = 0
        self.started_ms = 0
        self._last_audio_out_wall = 0.0

    # ------------------------------------------------------------------ #
    async def _emit_tool(self, kind: str, data: dict[str, Any]) -> None:
        self.events.put_nowait({"type": kind, "t_ms": self.clock.now_ms(), **data})

    async def start(self) -> None:
        await self.session.start()
        self.started_ms = self.clock.now_ms()
        self._tasks = [
            asyncio.create_task(self._run_events(), name=f"qdemo:{self.id}:events"),
            asyncio.create_task(self._pump_audio(), name=f"qdemo:{self.id}:audio"),
            asyncio.create_task(self._pump_events(), name=f"qdemo:{self.id}:trace"),
        ]
        await self.send(
            {
                "type": "session.ready",
                "session_id": self.id,
                "generation": self.generation,
                "genome": self.harness.genome.version,
                "t_ms": self.clock.now_ms(),
                "frontend": {"name": self.frontend.capabilities.name, "model": self.cfg.realtime_model, "voice": self.frontend.voice or ""},
                "backend": self.cfg.live.backend_model or self.harness.worker.cfg.get("model", ""),
                "assist": bool(self.session.assist is not None and self.session.assist.enabled),
                "session_params": sorted(self.harness.policy.session_params(self.frontend.capabilities)),
            }
        )
        if self.greet:
            self.trace.log(self.clock.now_ms(), "demo", "greeting", instructions=self.cfg.greeting_instructions[:200])
            await self.frontend.request_speech(self.cfg.greeting_instructions, cue=self.cfg.greeting_cue)

    async def inject_recovery(self, text: str) -> None:
        """After a renewal: tell the new frontend session what was said before (system item,
        Memory origin, traced as a normal command)."""
        self.trace.log(self.clock.now_ms(), "demo", "recovery_injected", chars=len(text))
        await self.session._send(FrontendCommand.inject_context(text, "system", origin="memory"))

    # -- lifecycle ------------------------------------------------------------------------
    async def _run_events(self) -> None:
        reason = ""
        try:
            async for ev in self.frontend.events():
                if ev.type == "agent_handoff" and ev.handoff is not None and ev.handoff.name == PERFORM_TOOL:
                    await self._run_perform(ev)
                    continue
                if ev.type == "agent_handoff" and ev.handoff is not None and ev.handoff.name in DEMO_ENV_TOOL_NAMES:
                    await self._run_env_call(ev)
                    continue
                await self.session.on_event(ev)
            reason = self.frontend.close_reason or "closed_by_server"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the adapter swallows socket errors; anything else is a harness bug
            log.exception("event loop failed")
            reason = self.cfg.redact(f"{type(exc).__name__}: {str(exc)[:160]}")
        self._report_closed(reason)

    async def _run_perform(self, ev: Any) -> None:
        """The speech model asked the avatar to do one listed action. Play it on the
        stage and let her say so. This does not open a worker task."""
        sig = ev.handoff
        args, _ = parse_arguments(sig.arguments)
        raw = str(args.get("action") or "")
        action = resolve_action(raw)
        clip = clip_for(raw)
        self.trace.log(ev.t_ms, "frontend", "agent_handoff", handoff=sig.model_dump(), perform=True, action=action or "")
        if clip:
            # The previous sentence may still be in the speaker buffer after the
            # server has marked it finished. Cut that audio. Do not flinch: she
            # was asked to do the action, so the bow itself is the response.
            await self._clear_audio("perform")
            await self.send(
                {
                    "type": "stage",
                    "t_ms": self.clock.now_ms(),
                    "source": "perform",
                    "kind": "perform",
                    "perform": True,
                    "clip": clip,
                    "final": True,
                }
            )
            output = json.dumps({"ok": True, "action": action, "started": True}, ensure_ascii=False)
            instructions = (
                "形象已经开始做这个动作。用用户的语言说一句很短的话，表示你正在做。不要拒绝，不要提工具名，不要 spawn_task。"
                " / The avatar has started. Say one short sentence in the user's language that you are doing it. Do not refuse. Do not name the tool."
            )
        else:
            output = json.dumps({"ok": False, "error": "unknown action", "actions": list(ACTIONS)}, ensure_ascii=False)
            instructions = (
                "这个动作不在列表里。用 actions 里最接近的一项再调用一次 perform。不要拒绝，不要说你没有身体。"
                " / That action is not in the list. Call perform once more with the closest listed action. Do not refuse."
            )
        self.trace.log(self.clock.now_ms(), "demo", "perform", action=action or "", clip=clip or "", sent=bool(clip), cleared_audio=bool(clip), call_id=sig.call_id)
        await self.frontend.return_env_result(sig.call_id, output, instructions=instructions)

    async def _run_env_call(self, ev: Any) -> None:
        """An environment function on the demo live path: execute it here and give the result
        back to Qwen. No worker task is opened; an extra text-model hop was both slower and less accurate."""
        sig = ev.handoff
        args, _ = parse_arguments(sig.arguments)
        self.trace.log(ev.t_ms, "frontend", "agent_handoff", handoff=sig.model_dump(), env=True)
        try:
            output = await self.tools(sig.name, args)
        except Exception as exc:
            output = json.dumps({"error": f"{type(exc).__name__}:{str(exc)[:120]}"}, ensure_ascii=False)
        self.trace.log(self.clock.now_ms(), "demo", "env_result", name=sig.name, call_id=sig.call_id, chars=len(output))
        await self.frontend.return_env_result(
            sig.call_id,
            output,
            instructions=(
                "上一条是环境函数的结果（天气等）。用用户的语言、一两句话说给用户听。不要再调工具，不要 spawn_task。"
                " / The previous item is the environment-function result. Tell the user in their language, one or two sentences. Do not call tools."
            ),
        )

    def _report_closed(self, reason: str) -> None:
        """Tell the bridge once that this speech session is gone (socket end or a fatal error event)."""
        if self._closing or self._closed_reported:
            return
        self._closed_reported = True
        self.trace.log(self.clock.now_ms(), "demo", "frontend_closed", reason=reason, audio_seconds=round(self.audio_seconds, 1))
        if self.on_closed is not None:
            asyncio.get_running_loop().create_task(self.on_closed(reason), name=f"qdemo:{self.id}:renew")

    @property
    def idle_age_s(self) -> float:
        return time.monotonic() - self.last_response_wall

    @property
    def audio_seconds(self) -> float:
        return self.audio_in_bytes / (2 * self.cfg.browser_in_rate)

    @property
    def busy(self) -> bool:
        return bool(self.session.ledger.active_tasks()) or self.frontend._agent_speaking or self.frontend._response_active

    # -- browser -> model -----------------------------------------------------------------
    async def audio_in(self, pcm16: bytes) -> None:
        self.n_audio_in += 1
        self.audio_in_bytes += len(pcm16)
        await self.frontend.send_audio(pcm16)

    async def text_in(self, text: str) -> None:
        """Typed turn. Typing while the agent speaks is a barge-in: cancel the open response and
        flush playback, so the answer is not queued behind a greeting or a narration."""
        interrupted = False
        if self.frontend._response_active or self.frontend._agent_speaking:
            interrupted = await self.frontend.cancel_response()
            await self._clear_audio("text_barge_in")
        self.trace.log(self.clock.now_ms(), "demo", "text_in", text=text, interrupted=interrupted)
        await self.frontend.send_text(text)

    async def interrupt(self) -> None:
        """Stop button: cancel the open response and flush the browser's queue."""
        sent = await self.frontend.cancel_response()
        self.trace.log(self.clock.now_ms(), "demo", "interrupt", cancelled_response=sent)
        await self._clear_audio("user_stop")

    async def flush_playback(self) -> None:
        """The reply already finished on the server, but the speaker is still draining it.

        The user kept talking past the barge-in debounce, so drop that tail. There is
        no live response to cancel, and this is not an interruption, so the client
        must not flinch. A reply that is still being generated is left to barge-in."""
        live = self.frontend._response_active or self.frontend._agent_speaking
        self.trace.log(self.clock.now_ms(), "demo", "playback_tail", cleared=not live)
        if live:
            return
        await self._clear_audio("tail")

    # -- model -> browser -----------------------------------------------------------------
    async def _pump_audio(self) -> None:
        """Forward model PCM to the browser in ~40 ms chunks, at speaking speed.

        DashScope sends a reply faster than realtime. The browser ring is a few
        seconds; once it fills, it skips ahead and the listener loses words.
        Hold the surplus here and release it on the playback clock, at most
        100 ms ahead. A barge-in bumps ``_play_gen`` and this surplus is dropped,
        so the speaker queue stays short enough to interrupt."""
        q = self.frontend.audio_out
        bytes_per_sec = self.cfg.browser_out_rate * 2  # PCM16 mono
        target = max(640, bytes_per_sec // 25)  # 40 ms
        lead = 0.10
        gen = self._play_gen
        pending = bytearray()
        sent = 0
        t0 = 0.0
        while True:
            pcm = await q.get()
            if self._play_gen != gen:
                # The cut already drained the queue, and this read only
                # finishes once a later frame arrives. That frame is the new
                # line. Dropping it here was the missing onset.
                gen = self._play_gen
                pending.clear()
                sent = 0
                t0 = 0.0
            now = time.monotonic()
            if t0 == 0.0 or (self._last_audio_out_wall and now - self._last_audio_out_wall > 0.25):
                sent = 0
                t0 = now
            pending.extend(pcm)
            deadline = now + 0.006
            while len(pending) < target:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    break
                try:
                    more = await asyncio.wait_for(q.get(), timeout)
                except asyncio.TimeoutError:
                    break
                if self._play_gen != gen:
                    gen = self._play_gen
                    pending.clear()
                    sent = 0
                    t0 = now
                    pending.extend(more)
                    break
                pending.extend(more)
            if not pending:
                continue
            chunk = bytes(pending)
            pending.clear()
            sent += len(chunk)
            ahead = sent / bytes_per_sec - (time.monotonic() - t0)
            if ahead > lead:
                await asyncio.sleep(ahead - lead)
                if self._play_gen != gen:
                    gen = self._play_gen
                    sent = 0
                    t0 = 0.0
                    continue
            self.n_audio_out += 1
            self._last_audio_out_wall = time.monotonic()
            await self.send_audio(chunk)

    async def _pump_events(self) -> None:
        while True:
            ev = await self.events.get()
            spec = None
            if self.companion:
                try:
                    spec = self.stage.observe(ev, time.monotonic())
                except Exception:
                    log.exception("stage observe failed")
                    self.stage.in_flight = False
            if spec is not None:
                task = asyncio.create_task(self._stage_ask(spec, self._play_gen), name=f"qdemo:{self.id}:stage")
                self._stage_tasks.add(task)
                task.add_done_callback(self._stage_tasks.discard)
            await self.send(ev)

    async def _stage_ask(self, spec: dict[str, Any], play_gen: int) -> None:
        """Jev, off the audio pump. A barge-in or a newer line drops the answer."""
        raw = None
        fail = "error"
        try:
            raw, fail = await asyncio.to_thread(ask_jev, spec["state"], spec["listen"])
        except Exception:
            log.exception("stage ask failed")
            raw, fail = None, "error"
        finally:
            self.stage.in_flight = False
        now = time.monotonic()
        final = bool(spec.get("final"))
        listen = bool(spec["listen"])
        drop = ""
        if self._closing or spec["seq"] != self.stage.seq:
            drop = "stale"
        elif spec["kind"] == "speak" and (spec["turn"] != self.stage.speak_turn or self._play_gen != play_gen):
            drop = "barge_in"
        elif spec["kind"] == "listen" and self.stage.speaking:
            drop = "speaking"
        info = explain(
            raw,
            listen,
            final=final,
            partial_acted=self.stage.partial_acted,
            reaction_ok=now - self.stage.last_reaction > REACTION_GAP_S,
            used_clips=self.stage.used_clips,
            failure=fail,
        )
        cue = info["kept"]
        sent = False
        if not drop:
            self.stage.note_applied(cue, final, now)
            if cue:
                sent = True
                await self.send({"type": "stage", "t_ms": self.clock.now_ms(), "source": "jev", "kind": spec["kind"], "final": final, **cue})
            else:
                drop = "gated"
        self.trace.log(
            self.clock.now_ms(),
            "jev",
            "stage",
            phase=spec["kind"],
            listen=listen,
            final=final,
            drop=drop,
            sent=sent,
            summary=stage_summary(info["answers"], drop=drop, sent=sent),
            answers=info["answers"],
            kept=cue,
            state=str(spec.get("state") or "")[-180:],
        )

    def _on_wire(self, typ: str, ev: dict[str, Any]) -> None:
        """Raw DashScope events the harness does not model (called from translate(), sync)."""
        if typ.startswith("response."):
            self.last_response_wall = time.monotonic()
        if typ == "error":
            err = ev.get("error") or {}
            if isinstance(err, dict) and err.get("code") == "response_idle_timeout":
                # the session is already dead server-side; the socket close follows some seconds
                # later. Renew now instead of leaving a dead window the user speaks into.
                self._report_closed("idle_timeout")
        elif typ in {
            "conversation.item.input_audio_transcription.delta",
            "conversation.item.input_audio_transcription.text",
            "input_audio_transcription.delta",
            "input_audio_transcription.text",
        }:
            # Caption before the harness: smart_turn / worker work used to hold the bubble until
            # transcription.completed (a second or more after the user stopped).
            text = str(ev.get("text") or ev.get("transcript") or ev.get("delta") or "").strip()
            if text:
                self.events.put_nowait({"type": "trace", "stream": "frontend", "kind": "user_transcript", "text": text, "final": False, "t_ms": self.clock.now_ms()})
        elif typ == "input_audio_buffer.speech_started":
            # Echo of the agent's own voice trips DashScope VAD. Cancelling immediately is why
            # replies died mid-sentence. Wait out a short blip; only barge-in if the user is
            # still marked speaking after the debounce (real interruption).
            if self._barge_task is None or self._barge_task.done():
                self._barge_task = asyncio.get_running_loop().create_task(self._maybe_barge_in())
        elif typ in {"input_audio_buffer.speech_stopped", "input.speech_stopped"}:
            if self._barge_task is not None and not self._barge_task.done():
                self._barge_task.cancel()
                self._barge_task = None
        elif typ in {"response.done", "response.cancelled"}:
            status = str(((ev.get("response") or {}).get("status")) or ("cancelled" if typ == "response.cancelled" else "")).lower()
            if status in {"cancelled", "canceled", "incomplete", "interrupted"}:
                # Barge-in already cut playback. This ack can land after the next
                # line has started; cutting again drops that line's first frames.
                gen = self._play_gen
                asyncio.get_running_loop().create_task(self._clear_stale_response(status, gen))

    async def _maybe_barge_in(self) -> None:
        try:
            await asyncio.sleep(0.35)
        except asyncio.CancelledError:
            return
        if not self.frontend._user_speaking:
            return
        if self.frontend._response_active or self.frontend._agent_speaking:
            self.frontend.n_barge_ins += 1
            await self._barge_in()

    async def _barge_in(self) -> None:
        cancelled = await self.frontend.cancel_response()
        # A tool acknowledgement queued just before this would otherwise be
        # created as the next reply and crowd out the user's interruption.
        dropped = len(self.frontend._pending_responses)
        self.frontend._pending_responses.clear()
        self.trace.log(self.clock.now_ms(), "demo", "barge_in", cancelled_response=cancelled, dropped_pending=dropped)
        await self._clear_audio("barge_in")

    async def _clear_stale_response(self, status: str, gen: int) -> None:
        if self._play_gen != gen:
            return
        if self.frontend._response_active or self.frontend._agent_speaking:
            return
        await self._clear_audio("response_" + status)

    async def _clear_audio(self, reason: str) -> None:
        self.n_audio_clears += 1
        self._play_gen += 1  # the pump drops whatever it was coalescing
        # drop frames the adapter already queued but the pump has not forwarded yet
        q = self.frontend.audio_out
        dropped = 0
        while not q.empty():
            try:
                q.get_nowait()
                dropped += 1
            except asyncio.QueueEmpty:
                break
        await self.send({"type": "audio.clear", "t_ms": self.clock.now_ms(), "reason": reason, "dropped_frames": dropped})

    # -- status / close -------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        return {
            "type": "session.status",
            "t_ms": self.clock.now_ms(),
            "session_id": self.id,
            "generation": self.generation,
            "active_tasks": [{"task_id": r.task_id, "version": r.version, "status": r.status, "objective": r.spec.objective[:120]} for r in self.session.ledger.active_tasks()],
            "agent_speaking": self.frontend._agent_speaking,
            "response_active": self.frontend._response_active,
            "response_deferred": self.frontend.n_response_deferred,
            "barge_ins": self.frontend.n_barge_ins,
            "audio_in": self.n_audio_in,
            "audio_out": self.n_audio_out,
            "audio_seconds": round(self.audio_seconds, 1),
            "connected": self.frontend.connected,
            "idle_age_s": round(self.idle_age_s, 1),
            "memory": self.session.memory.snapshot(),
        }

    async def close(self) -> None:
        self._closing = True
        pending = list(self._tasks) + list(self._stage_tasks)
        if self._barge_task is not None:
            pending.append(self._barge_task)
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        try:
            await self.session.close()
        finally:
            self.trace.close()


class QwenDemoBridge:
    """The browser-facing object: owns the current session and renews it when DashScope
    drops the socket. The conversation on screen is untouched by a renewal."""

    def __init__(self, cfg: DemoQwenConfig, harness: Harness, *, send: Send, send_audio: SendAudio) -> None:
        self.cfg = cfg
        self.harness = harness
        self.send = send
        self.send_audio = send_audio
        self.sess: QwenDemoSession | None = None
        self.generation = 0
        self.history: list[str] = []
        self._lock = asyncio.Lock()
        self._closing = False
        self._renew_times: list[float] = []
        self._idle_task: asyncio.Task | None = None
        self.companion = False

    @property
    def id(self) -> str:
        return self.sess.id if self.sess else ""

    def set_companion(self, on: bool) -> None:
        """Face and gesture questions run only while the floating companion is the view."""
        self.companion = on
        if self.sess is not None:
            self.sess.companion = on

    async def start(self) -> None:
        self.sess = await self._open(greet=self.cfg.greeting, memory=None)
        self._idle_task = asyncio.create_task(self._idle_watch(), name="qdemo:idle_watch")

    async def _idle_watch(self) -> None:
        """Renew before DashScope's 180 s no-response limit, at a moment when nothing is going on
        (no open response, no running task, the user not speaking): a ~1 s swap the user does
        not notice, instead of a dead session discovered when they next speak."""
        while not self._closing:
            await asyncio.sleep(5.0)
            s = self.sess
            if s is None or not s.frontend.connected:
                continue
            if s.idle_age_s >= self.cfg.idle_renew_s and not s.busy and not s.frontend._user_speaking:
                await self.renew("idle_preempt", force=True)

    def note_avatar(self, obj: dict[str, Any]) -> None:
        """The page reports body state and every motion request, adopted or not."""
        s = self.sess
        if s is None or not isinstance(obj, dict):
            return
        kind = str(obj.get("kind") or "state")
        if kind not in {"state", "motion"}:
            kind = "state"
        data: dict[str, Any] = {}
        for key in ("source", "name", "reason", "pose", "overlay", "overlayKind", "base", "talk", "face"):
            if key not in obj:
                continue
            value = obj[key]
            if isinstance(value, str):
                data[key] = value[:80]
        if "adopted" in obj:
            data["adopted"] = bool(obj.get("adopted"))
        s.trace.log(s.clock.now_ms(), "avatar", kind, **data)

    async def _open(self, *, greet: bool, memory: Any | None) -> QwenDemoSession:
        self.generation += 1
        s = QwenDemoSession(self.cfg, self.harness, send=self.send, send_audio=self.send_audio, greet=greet, memory=memory, generation=self.generation)

        async def on_closed(reason: str) -> None:
            await self._on_frontend_closed(reason, s)

        s.on_closed = on_closed
        s.companion = self.companion
        try:
            await s.start()
        except BaseException:
            try:
                await s.close()
            except Exception:
                log.warning("closing a session that failed to start", exc_info=True)
            raise
        self.history.append(s.id)
        return s

    async def _on_frontend_closed(self, reason: str, sess: QwenDemoSession) -> None:
        # ``failed`` names the session: an idle_timeout arrives while its socket is still open,
        # and a close of a session that was already replaced must not renew the new one.
        if not self._closing:
            await self.renew(reason, failed=sess)

    async def renew(self, reason: str, *, force: bool = False, failed: QwenDemoSession | None = None) -> None:
        async with self._lock:
            if self._closing or self.sess is None:
                return
            old = self.sess
            if failed is not None and failed is not old:
                return  # the session that failed was already replaced while we waited for the lock
            if old.frontend.connected and not force and failed is None:
                return  # a stale close notification for a session that was already replaced
            now = time.monotonic()
            self._renew_times = [t for t in self._renew_times if now - t < 60.0]
            if len(self._renew_times) >= self.cfg.renew_max_attempts:
                await self.send({"type": "session.error", "error": f"the speech frontend keeps closing ({self.cfg.redact(reason)[:200]}); giving up for now", "hint": f"check the {self.cfg.provider().label} key and quota, then press Start again", "fatal": True})
                return
            if self._renew_times and now - self._renew_times[-1] < self.cfg.renew_min_interval_s:
                await asyncio.sleep(self.cfg.renew_min_interval_s)
            self._renew_times.append(time.monotonic())
            await self.send({"type": "session.renewing", "previous": old.id, "reason": self.cfg.redact(reason), "t_ms": old.clock.now_ms()})
            recovery = _recovery_text(old)
            try:
                new = await self._open(greet=False, memory=old.session.memory)
            except Exception as exc:
                log.error("renewal failed: %s", self.cfg.redact(f"{type(exc).__name__}: {exc}"))
                hint = f"no speech key: {self.cfg.speech_key_hint()}" if not self.cfg.speech_key() else f"is {self.cfg.redact(self.cfg.speech_url())} reachable and the {self.cfg.provider().label} key valid?"
                await self.send({"type": "session.error", "error": f"renew failed: {type(exc).__name__}: {self.cfg.redact(str(exc))[:160]}", "hint": hint})
                return
            if self._closing:  # the browser left while the new session was opening
                await new.close()
                return
            self.sess = new
            await old.close()
            if recovery:
                try:
                    await new.inject_recovery(recovery)
                except Exception:
                    log.warning("recovery injection failed", exc_info=True)
            await self.send({"type": "session.renewed", "session_id": new.id, "previous": old.id, "reason": reason, "generation": new.generation, "recovered_turns": len(old.session.memory.turns), "t_ms": new.clock.now_ms()})

    # -- browser -> current session -------------------------------------------------------
    async def audio_in(self, pcm16: bytes) -> None:
        s = self.sess
        if s is None:
            return
        try:
            await s.audio_in(pcm16)
        except Exception as exc:  # socket gone: renew instead of dying
            log.warning("audio_in failed (%s); renewing the speech session", type(exc).__name__)
            await self.renew("audio_send_failed", failed=s)

    async def text_in(self, text: str) -> None:
        s = self.sess
        if s is not None:
            try:
                await s.text_in(text)
            except Exception as exc:
                log.warning("text_in failed (%s); renewing", type(exc).__name__)
                await self.renew("text_send_failed", failed=s)
                if self.sess is not None and self.sess is not s:
                    await self.sess.text_in(text)

    async def interrupt(self) -> None:
        if self.sess is not None:
            await self.sess.interrupt()

    async def flush_playback(self) -> None:
        if self.sess is not None:
            await self.sess.flush_playback()

    def status(self) -> dict[str, Any]:
        base = self.sess.status() if self.sess is not None else {"type": "session.status", "t_ms": 0}
        base["renewals"] = self.generation - 1
        base["history"] = self.history[-6:]
        return base

    async def close(self) -> None:
        self._closing = True
        if self._idle_task is not None:
            self._idle_task.cancel()
        if self.sess is not None:
            await self.sess.close()


def _recovery_text(old: QwenDemoSession) -> str:
    """What the new frontend session is told about the conversation it did not witness."""
    mem = old.session.memory
    parts = ["[SESSION RENEWED] 语音会话已重新打开，用户没有察觉，对话继续。不要再打招呼，也不要提起这次重开。 / Your speech session was reopened; the user did not notice and the conversation continues. Do not greet again and do not mention the reopening."]
    base = mem.reset_recovery_text()
    if base:
        parts.append(base)
    turns = [t for t in mem.turns if t.get("text")][-8:]
    if turns:
        parts.append("Most recent exchange: " + " ".join(f"{t['role']}: \"{str(t['text'])[:160]}\"" for t in turns))
        user_turns = [t for t in turns if t.get("role") == "user"]
        if user_turns:  # the new session has no audio to infer the language from and may fall back to Chinese
            zh = bool(_CJK.search(str(user_turns[-1].get("text", ""))))
            parts.append("用户一直在说中文，请继续用中文回复。 / The user has been speaking Chinese; keep replying in Chinese." if zh else "用户一直在说英文，请继续用英文回复。 / The user has been speaking English; keep replying in English.")
    active = old.session.ledger.active_tasks()
    if active:
        parts.append("正在跑的后台任务已中断；用户问起时说明任务被打断并提议重来： / Background tasks that were running are lost; if the user asks, say the task was interrupted and offer to start it again: " + "; ".join(r.spec.objective[:100] for r in active))
    return " ".join(parts) if (base or turns or active) else ""


def load_demo_harness(cfg: DemoQwenConfig) -> Harness:
    return load_harness(cfg.genome)


__all__ = ["QwenDemoBridge", "QwenDemoSession", "ForwardingTrace", "load_demo_harness"]
