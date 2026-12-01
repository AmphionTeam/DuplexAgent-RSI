"""HarnessSession: the runtime that binds frontend events to genome decisions
and asynchronous worker execution.

Protected component. Frozen collaboration principles (see docs/harness.md and
duplexagent/rsi/principles.py) enforced here:
  P1  Only a frontend handoff signal starts a task (tool call, text marker, or
      the locked Assist module)—never user ASR alone.
  P2  The harness never mutes, blocks, cuts, or replaces the frontend's speech.
  P3  Acceptance precedes completion: the worker runs asynchronously and the
      event loop is never blocked on it. Module judgments (``ctx.decisions``)
      run off the event loop when networked and *before* taking ``_collab``;
      the ledger revision is re-checked under the lock and re-parsed only if
      the ledger moved meanwhile, so slow decisions never stall other handoffs.
  P4  Only the current version of a task is delivered, at most once (ledger);
      stale, superseded, or cancelled results are dropped and traced.
  P5  Results reach the user only through the frontend's own generation.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

from duplexagent.backends.base import Backend
from duplexagent.core.capabilities import FrontendCapabilities
from duplexagent.core.clock import Clock, RealClock
from duplexagent.core.events import FrontendCommand, FrontendEvent, HandoffSignal
from duplexagent.core.task import LedgerError, TaskLedger, TaskRecord, WorkerResult
from duplexagent.core.trace import TraceLogger
from duplexagent.decisions import Decider, DecisionEngine, load_specs
from duplexagent.frontends.base import FrontendPort
from duplexagent.harness import Harness
from duplexagent.harness.base import HarnessContext, WorkerRequest
from duplexagent.harness.guard import Guard, GuardViolation


class HarnessSession:
    def __init__(
        self,
        harness: Harness,
        frontend: FrontendPort,
        backend: Backend,
        *,
        clock: Clock | None = None,
        trace: TraceLogger | None = None,
        session_id: str = "",
        max_concurrent_tasks: int = 3,
        decisions: DecisionEngine | None = None,
    ) -> None:
        self.harness = harness
        self.frontend = frontend
        self.backend = backend
        self.clock = clock or RealClock()
        self.session_id = session_id or uuid4().hex[:8]
        self.trace = trace or TraceLogger(session_id=self.session_id)
        self.caps: FrontendCapabilities = frontend.capabilities
        self.ledger = TaskLedger(
            max_concurrent=max_concurrent_tasks,
            on_transition=lambda row: self.trace.log(row["t_ms"], "task", "transition", **{k: v for k, v in row.items() if k != "t_ms"}),
        )
        self.memory = harness.new_memory()
        self.assist = harness.new_assist() if hasattr(harness, "new_assist") else None
        if getattr(harness, "conductor", None) is None:
            from duplexagent.harness.conductor import Conductor

            self.conductor = Conductor(harness.genome)
        else:
            self.conductor = harness.conductor
        self.guard = Guard(self.caps)
        if decisions is None:
            from duplexagent.decision import default_engine

            decisions = default_engine()
        self.decisions = Decider(decisions, load_specs(harness.genome.root), sink=self.trace.log, now_ms=self.clock.now_ms)
        self.ctx = HarnessContext(
            clock=self.clock,
            capabilities=self.caps,
            ledger=self.ledger,
            memory=self.memory,
            trace=self.trace,
            genome=harness.genome,
            session_id=self.session_id,
            decisions=self.decisions,
        )
        extra = getattr(backend, "context_extra", None)
        if callable(extra):  # e.g. the agent windows a coding-agent backend keeps
            self.ctx.extra.update(extra() or {})
        if self.ctx.extra.get("agent_windows") is not None:
            # each window holds a long job; the fairness cap would silently stop the oldest
            self.ledger.max_concurrent = max(self.ledger.max_concurrent, 8)
        self._bg: set[asyncio.Task] = set()
        # task_id -> record a running backend execution now answers for (a refine the backend
        # took as a steer: the same execution continues and commits under the new version)
        self._steered: dict[str, TaskRecord] = {}
        # (task_id, version) -> epoch of the preemptive hold currently on that record
        self._holds: dict[tuple[str, int], int] = {}
        self._hold_epoch = 0
        self._delivery_lock = asyncio.Lock()
        # Held across an intake read and the ledger writes that follow it.
        # Not held across frontend sends or the worker's own model call.
        self._collab = asyncio.Lock()
        self._last_delivery_ms: int | None = None
        self._delivery_tasks: dict[tuple[str, int], asyncio.Task] = {}
        self._last_agent_speech_start_ms: int | None = None
        self._last_call_ms = -10_000  # the frontend's latest whole tool call
        self.commands: list[FrontendCommand] = []
        self.errors: list[dict[str, Any]] = []
        self._deciding = 0  # a decision is in a thread; the live runner must not close over it

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        await self.frontend.connect()
        await self.configure_frontend()
        describe = getattr(self.backend, "describe", None)
        self.trace.log(
            self.now,
            "session",
            "start",
            frontend=self.caps.name,
            genome=self.harness.genome.version,
            backend=describe() if callable(describe) else {"name": getattr(self.backend, "name", type(self.backend).__name__)},
            decisions={"transport": self.decisions.engine.name, "declared": sorted(self.decisions.specs)},
        )

    async def configure_frontend(self) -> None:
        pol = self.harness.policy
        tool_choice: Any = pol.tool_choice(self.caps)
        if self.assist is not None:
            assisted_tc = self.assist.tool_choice(self.caps, tool_choice)
            if assisted_tc != tool_choice:
                # form D: the frontend's decoder gets a positive-trigger policy; every call it opens
                # because of it comes back tagged by the frontend (assisted="decoder_trigger")
                spec = assisted_tc if isinstance(assisted_tc, dict) else {"type": assisted_tc}
                self.ctx.decide("assist", "tool_choice", mode=spec.get("type"), n_cues=len(spec.get("cues") or []), option_letters=spec.get("option_letters"), min_words=spec.get("min_words"), base=tool_choice)
                tool_choice = assisted_tc
        params = pol.session_params(self.caps) if hasattr(pol, "session_params") else {}
        if params:
            self.ctx.decide("policy", "session_params", keys=sorted(params))
        cmd = FrontendCommand.configure(pol.frontend_instructions(self.caps), pol.frontend_tools(self.caps), tool_choice, session_params=params)
        op, cl = pol.text_marker()
        cmd.payload = {"text_marker": {"open": op, "close": cl}, "handoff_tools": sorted(pol.handoff_tool_names())}
        await self._send(cmd)
        rejected = getattr(self.frontend, "rejected_session_params", None)
        if rejected:
            self.ctx.decide("policy", "session_params_rejected", keys=list(rejected))

    async def run_forever(self) -> None:
        """Live mode: consume the adapter's event stream until it ends."""
        async for ev in self.frontend.events():
            await self.on_event(ev)

    async def close(self) -> None:
        for t in list(self._bg):
            t.cancel()
        await asyncio.gather(*self._bg, return_exceptions=True)
        await self.frontend.close()
        self.trace.log(self.now, "session", "close", ledger=self.ledger.snapshot(), memory=self.memory.snapshot())
        self.trace.close()

    @property
    def now(self) -> int:
        return self.clock.now_ms()

    def idle(self) -> bool:
        return not self.ledger.active_tasks() and not any(not t.done() for t in self._bg)

    # ------------------------------------------------------------------ #
    # inbound events
    # ------------------------------------------------------------------ #
    async def on_event(self, ev: FrontendEvent) -> None:
        extra: dict[str, Any] = {}
        if ev.raw.get("sim_kind"):
            extra["sim_kind"] = ev.raw["sim_kind"]  # simulator ground truth, used only to validate the scorer
        if ev.type == "agent_handoff" and ev.handoff is not None and ev.handoff.assisted == "decoder_trigger":
            # a real call the frontend's decoder opened under Assist's tool_choice: the evidence is the
            # frontend's own call (this row), reported as such by the frontend (raw.native_provenance)
            extra["assisted"] = "decoder_trigger"
            extra["evidence_kind"] = "frontend_call"
            extra["evidence_t_ms"] = ev.t_ms
        self.trace.log(ev.t_ms, "frontend", ev.type, text=ev.text, final=ev.final, reason=ev.reason, handoff=ev.handoff.model_dump() if ev.handoff else None, **extra)
        self.memory.observe(ev)
        if ev.type == "agent_speech_started":
            self._last_agent_speech_start_ms = ev.t_ms
        if ev.type == "user_transcript" and ev.final and (ev.text or "").strip():
            await self._preempt_from_user(ev.text.strip())
        await self._conduct("on_frontend_event", self.conductor.on_frontend_event, self.ctx, ev)
        if ev.type == "agent_handoff" and ev.handoff is not None:
            if self.assist is not None:
                self.assist.observe(self.ctx, ev)  # bookkeeping: the call completed on its own
            if (ev.handoff.raw or {}).get("cut_off"):
                self._spawn(self._settle_cut_call(ev.handoff), name=f"cut-call:{ev.handoff.call_id}")
            else:
                self._last_call_ms = ev.t_ms
                await self._on_handoff(ev.handoff)
        elif ev.type == "context_reset":
            await self._on_context_reset()
        elif ev.type in {"user_speech_stopped", "agent_speech_stopped", "tick"}:
            # delivery loops re-check on their own timers; nothing else to do
            pass
        if self.assist is not None and ev.type != "agent_handoff":
            for sig in self.assist.observe(self.ctx, ev):
                await self._on_assisted_handoff(sig, ev)

    async def _settle_cut_call(self, signal: HandoffSignal, *, quiet_ms: int = 1000, no_text_ms: int = 2500, max_ms: int = 8000) -> None:
        """A call whose arguments were cut off with its response. The user was still
        talking; their whole utterance, once it settles, is the request. The frontend made
        the call, so this is still its handoff (P1); only the objective comes from speech."""
        mem = self.memory
        began = int(getattr(mem, "user_turn_start_ms", self.now))
        t0 = self.now
        while self.now - t0 < max_ms:
            # the user stopped, and the last stretch of speech has its transcript (measured:
            # it lands ~400 ms after the stop), or none came for a while
            transcribed = mem.last_user_text_ms >= mem.last_user_audio_ms and self.now - mem.last_user_text_ms >= quiet_ms
            if not mem.user_speaking and mem.last_user_turn_ms() >= began and (transcribed or self.now - mem.last_user_audio_ms >= no_text_ms):
                break
            await self.clock.sleep(self.caps.tick_ms)
        joined = getattr(mem, "user_text_since", None)
        text = joined(began) if joined is not None else mem.settled_user_text(self.now)
        # measured: the frontend often calls again on the final transcript; that call stands
        again = self._last_call_ms >= t0
        self.trace.log(self.now, "module", "cut_call_settled", call_id=signal.call_id, name=signal.name, partial=str((signal.raw or {}).get("partial_arguments") or "")[:160], objective=text[:200], waited_ms=self.now - t0, dropped="called_again" if again else None)
        if again or not text.strip():
            return
        args = {"objective": text} if signal.name in {"spawn_task", "refine_task", "replace_task"} else {}
        await self._on_handoff(signal.model_copy(update={"arguments": args}))

    async def _on_assisted_handoff(self, sig: HandoffSignal, ev: FrontendEvent) -> None:
        """A delegation the frontend started and Assist completed. Recorded as a frontend
        handoff row *marked assisted* with its evidence (P1 checks that the evidence is the
        frontend's own: a streamed call or its final transcript), then handled like any handoff."""
        if sig.assisted == "partial_call":
            kind, text = "agent_handoff_partial", str(sig.raw.get("streamed_arguments") or "")[:160]
        else:
            kind, text = ev.type, (ev.text or "")[:160]
        self.trace.log(self.now, "frontend", "agent_handoff", handoff=sig.model_dump(), assisted=sig.assisted, evidence_t_ms=sig.raw.get("evidence_t_ms"), evidence_kind=kind, evidence_text=text)
        await self._on_handoff(sig)

    async def _on_handoff(self, signal: HandoffSignal) -> None:
        slotless = signal.channel == "assist_promise"  # no call was opened on the frontend: nothing to answer on a call_id
        send: FrontendCommand | None = None
        rec: TaskRecord | None = None
        previous: TaskRecord | None = None  # the version a refine supersedes
        hold = None
        # Decide off the lock, on the ledger as it is now. If it moved by the time the lock is
        # ours (another handoff or a worker commit landed), decide again on the settled state;
        # answers already given are cached, so the second pass does not wait on the model.
        revision = self.ledger.revision
        decision = await self._offload(self.harness.intake.parse, self.ctx, signal, ref={"call_id": signal.call_id})
        async with self._collab:
            if self.ledger.revision != revision:
                self.trace.log(self.now, "module", "reparse", module="intake", call_id=signal.call_id, revision_was=revision, revision_now=self.ledger.revision)
                decision = await self._offload(self.harness.intake.parse, self.ctx, signal, ref={"call_id": signal.call_id, "reparse": True})
            self.ctx.decide("intake", "decision", control=decision.control, valid=decision.valid, reason=decision.reason, repairs=decision.repairs, target=decision.target_task_id, spec=decision.spec.model_dump() if decision.spec else None, call_id=signal.call_id)
            if not decision.valid or decision.control == "ignore":
                if slotless:
                    return
                if decision.valid and decision.reason == "duplicate_handoff":
                    payload = self.harness.hold.on_control(self.ctx, decision)
                    self.ctx.decide("hold", "control_reply", control="duplicate", target=decision.target_task_id, payload=payload)
                    send = FrontendCommand.handoff_result(signal.call_id, payload, origin="hold")
                else:
                    send = FrontendCommand.handoff_result(signal.call_id, {"status": "ignored", "reason": decision.reason}, origin="intake")
            elif decision.control in {"cancel", "status"}:
                if decision.control == "cancel" and decision.target_task_id:
                    cancelled = self.ledger.cancel(decision.target_task_id, self.now, reason="user")
                    self._cancel_bg_for(cancelled)
                payload = self.harness.hold.on_control(self.ctx, decision)
                for tid in payload.pop("_told", []) or []:
                    told = self.ledger.get(tid)
                    if told is not None and told.status == "completed" and told.result is not None:
                        self.ledger.mark_delivered(tid, told.version, self.now)
                        self.memory.record_delivery(tid, told.version, told.result.spoken_answer, self.now)
                        self.trace.log(self.now, "task", "delivered", task_id=tid, version=told.version, via="status_reply")
                self.ctx.decide("hold", "control_reply", control=decision.control, payload=payload)
                send = FrontendCommand.handoff_result(signal.call_id, payload, origin="hold")
            else:
                assert decision.spec is not None
                live_before = self.ledger.active_tasks()
                rec = self.ledger.accept(decision.spec, self.now)
                for old in live_before:
                    if old.task_id != rec.task_id and old.status == "superseded":
                        self._cancel_bg_for(old)  # the fairness cap retired it: its result would only be dropped
                if rec.spec.relation.kind == "refine" and rec.version > 1:
                    previous = self.ledger._records.get((rec.task_id, rec.version - 1))
                elif rec.spec.relation.kind == "replace" and rec.spec.relation.target_task_id:
                    # Replacing a game cancels that ledger row. Stop its coder too, or it
                    # keeps writing and the cancelled app still appears on screen.
                    self._cancel_bg_for(self.ledger.get(rec.spec.relation.target_task_id))
                self.trace.log(self.now, "task", "accepted", task_id=rec.task_id, version=rec.version, relation=rec.spec.relation.kind, objective=rec.spec.objective, call_id=signal.call_id, assisted=signal.assisted or None)
                hold = self.harness.hold.on_accept(self.ctx, rec)
                self.ctx.decide("hold", "receipt", task_id=rec.task_id, version=rec.version, receipt=hold.receipt, speak_hint=hold.speak_hint, suppressed="assist_promise" if slotless else None)
        if rec is None:
            if send is not None:
                await self._send(send)
            return
        assert hold is not None
        if not slotless:  # the frontend's own promise ("let me check") already served as the receipt
            await self._send_interim(FrontendCommand.handoff_result(signal.call_id, hold.receipt, origin="hold"))
            await self._conduct("after_receipt", self.conductor.after_receipt, self.ctx, rec, hold)
        if previous is not None and await self._steer(previous, rec):
            pass  # the execution already running for this task took the correction
        else:
            self._cancel_bg_for(previous)
            self._spawn(self._run_worker(rec), name=f"worker:{rec.task_id}v{rec.version}")
        if hold.progress_after_ms and self.caps.interim_tool_outputs:
            self._spawn(self._progress_loop(rec, hold.progress_after_ms, hold.progress_every_ms), name=f"progress:{rec.task_id}v{rec.version}")

    async def _offload(self, fn, *args, ref: dict[str, Any] | None = None):
        """Run a module call that may ask the decision model. A networked transport is waited
        on in a thread; an in-process one (lexical, replay, off) runs inline, which keeps
        virtual-time simulation deterministic."""
        def call():
            with self.decisions.scope(**(ref or {})):
                return fn(*args)

        if self.decisions.blocking:
            self._deciding += 1
            try:
                return await asyncio.to_thread(call)
            finally:
                self._deciding -= 1
        return call()

    async def _steer(self, previous: TaskRecord, rec: TaskRecord) -> bool:
        """Offer a refine to the backend execution that is still running for this task.

        A backend that can take a correction mid-run (``steer``) keeps its work: the same
        execution continues and its result is committed under the new version. Anything
        else, including a refusal or an error, falls back to cancel-and-restart."""
        steer = getattr(self.backend, "steer", None)
        if steer is None or not self._worker_running(previous):
            return False
        try:
            request = await self._offload(self.harness.worker.build_request, self.ctx, rec.spec, ref={"task_id": rec.task_id, "version": rec.version})
            taken = bool(await steer(rec.task_id, request))
        except Exception as exc:  # noqa: BLE001 - a backend bug must not strand the refine
            self.trace.log(self.now, "worker", "steer_error", task_id=rec.task_id, version=rec.version, error=f"{type(exc).__name__}:{str(exc)[:160]}")
            return False
        self.trace.log(self.now, "worker", "steer", task_id=rec.task_id, version=rec.version, from_version=previous.version, taken=taken)
        if not taken:
            return False
        async with self._collab:
            if self.ledger.start(rec.task_id, rec.version, self.now) is None:
                return False
            self._steered[rec.task_id] = rec
        self.trace.log(self.now, "task", "running", task_id=rec.task_id, version=rec.version, steered_from=previous.version)
        return True

    def _worker_running(self, rec: TaskRecord) -> bool:
        base = self._steered.get(rec.task_id)
        names = {f"worker:{rec.task_id}v{rec.version}"}
        if base is not None:  # an execution steered earlier still runs under its first version's name
            names |= {t.get_name() for t in self._bg if t.get_name().startswith(f"worker:{rec.task_id}v")}
        return any(t.get_name() in names and not t.done() for t in self._bg)

    async def _send_interim(self, cmd: FrontendCommand) -> None:
        """Receipt / progress outputs: sent only where the frontend can take more than one
        output per call. A one-slot frontend acknowledges natively via the
        tool's ack_messages, and the slot is kept for the terminal result."""
        if self.caps.interim_tool_outputs:
            await self._send(cmd)
            return
        self.trace.log(self.now, "command", "interim_suppressed", origin=cmd.origin, call_id=cmd.call_id, payload=cmd.payload, reason="frontend_single_tool_output_slot")

    async def _on_context_reset(self) -> None:
        text = self.memory.reset_recovery_text()
        self.ctx.decide("memory", "reset_recovery", injected=bool(text and self.caps.mid_session_context_injection))
        if text and self.caps.mid_session_context_injection:
            await self._send(FrontendCommand.inject_context(text, "system", origin="memory"))

    # ------------------------------------------------------------------ #
    # worker execution (P3: asynchronous)
    # ------------------------------------------------------------------ #
    async def _run_worker(self, rec: TaskRecord) -> None:
        async with self._collab:
            started = self.ledger.start(rec.task_id, rec.version, self.now)
        if started is None:
            return
        self.trace.log(self.now, "task", "running", task_id=rec.task_id, version=rec.version)
        build_error = ""
        try:
            request = await self._offload(self.harness.worker.build_request, self.ctx, rec.spec, ref={"task_id": rec.task_id, "version": rec.version})
        except Exception as exc:  # noqa: BLE001 - a request-builder bug (default or genome override) fails the task instead of stranding it in "running"
            build_error = f"build_request_exception:{type(exc).__name__}:{str(exc)[:160]}"
            request = WorkerRequest(task_id=rec.task_id, version=rec.version, relation=rec.spec.relation.kind, objective=rec.spec.objective)
        self.trace.log(self.now, "worker", "request", task_id=rec.task_id, version=rec.version, route=request.route, model=request.model, n_messages=len(request.messages), tools=[t.get("function", {}).get("name", t.get("name")) for t in request.tools], system_chars=len(request.messages[0]["content"]) if request.messages else 0)

        def current() -> TaskRecord:
            return self._steered.get(rec.task_id, rec)

        async def on_partial(text: str) -> None:
            cur = current()
            self.ledger.note_progress(cur.task_id, cur.version, self.now, text)
            self.trace.log(self.now, "worker", "partial", task_id=cur.task_id, version=cur.version, text=text)

        async def on_event(kind: str, **data: Any) -> None:
            """Structured backend events (an agent's tool use, a file written, a permission
            asked): traced under the task so a slow or wrong run can be read step by step."""
            cur = current()
            self.trace.log(self.now, "worker", "event", task_id=cur.task_id, version=cur.version, event=kind, **data)

        v0 = self.now
        try:
            if build_error:
                raw = {"error": build_error, "content": ""}
            elif getattr(self.backend, "accepts_events", False):
                raw = await self.backend.run(request, on_partial=on_partial, on_event=on_event)
            else:
                raw = await self.backend.run(request, on_partial=on_partial)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # backend crashed
            raw = {"error": f"backend_exception:{type(exc).__name__}:{str(exc)[:160]}", "content": ""}
        latency = self.now - v0
        rec = self._steered.pop(rec.task_id, rec)  # a steered execution answers for the latest version
        try:
            result = self.harness.worker.parse_response(rec.spec, raw, latency)
        except Exception as exc:  # a parser bug (default or genome override) must surface as a failed task, never strand it in "running"
            result = WorkerResult(task_id=rec.task_id, version=rec.version, status="error", error=f"parse_exception:{type(exc).__name__}:{str(exc)[:160]}", latency_ms=latency, raw={k: v for k, v in raw.items() if k != "content"})
        self.trace.log(
            self.now,
            "worker",
            "result",
            task_id=rec.task_id,
            version=rec.version,
            status=result.status,
            spoken_answer=result.spoken_answer,
            error=result.error,
            latency_ms=latency,
            tool_calls=result.tool_calls,
            route=raw.get("route") or request.route,
            **({"route_fallback": raw["route_fallback"]} if raw.get("route_fallback") else {}),
            **({"agent": raw["agent"]} if isinstance(raw.get("agent"), dict) else {}),
        )
        failed = None
        async with self._collab:
            committed, verdict = self.ledger.commit(result, self.now)
            self.trace.log(self.now, "task", "commit", task_id=rec.task_id, version=rec.version, verdict=verdict)
            if verdict == "committed" and committed is not None:
                self._spawn(self._delivery_loop(committed), name=f"deliver:{rec.task_id}v{rec.version}")
            elif verdict == "failed" and committed is not None:
                plan = self.harness.deliver.render_failure(self.ctx, committed)
                self.ctx.decide("deliver", "failure", task_id=rec.task_id, version=rec.version, payload=plan.payload, channel=plan.channel)
                failed = (committed, plan)
            else:
                self.trace.log(self.now, "task", "dropped_result", task_id=rec.task_id, version=rec.version, verdict=verdict)
        if failed is not None:
            await self._emit_plan(failed[0], failed[1])

    async def _progress_loop(self, rec: TaskRecord, after_ms: int, every_ms: int | None) -> None:
        await self.clock.sleep(after_ms)
        while rec.status == "running":
            upd = self.harness.hold.on_progress(self.ctx, rec, self.now - rec.accepted_ms)
            if upd is None:
                return
            self.ctx.decide("hold", "progress", task_id=rec.task_id, version=rec.version, payload=upd.payload)
            self.ledger.note_progress(rec.task_id, rec.version, self.now, "progress_update_sent")
            call_id = str(rec.spec.raw_call.get("call_id", ""))
            if self.caps.result_channel == "inject_context" and self.caps.mid_session_context_injection:
                # the call slot is single-use and already carried the receipt: progress rides the context channel
                await self._send(FrontendCommand.inject_context("[TASK PROGRESS] " + str(upd.payload.get("note") or "Still working on it."), "tool", origin="hold"))
            else:
                await self._send(FrontendCommand.handoff_result(call_id, upd.payload, origin="hold"))
            await self._conduct("after_progress", self.conductor.after_progress, self.ctx, rec, upd)
            if not every_ms:
                return
            await self.clock.sleep(every_ms)

    # ------------------------------------------------------------------ #
    # delivery (P4/P5 enforced by the ledger)
    # ------------------------------------------------------------------ #
    async def _delivery_loop(self, rec: TaskRecord) -> None:
        """Wait for a delivery slot (Deliver decides *when*), then emit once.

        Deliveries are serialised (protected invariant): two results that
        become ready together must not be injected back-to-back, or the
        frontend will talk over its own first answer."""
        t_ready = self.now
        waiting_on_hold = False
        while True:
            if rec.status != "completed":
                self.trace.log(self.now, "task", "delivery_abandoned", task_id=rec.task_id, version=rec.version, status=rec.status)
                return
            if rec.delivery_hold:
                # The user seems to be changing this request. The result waits until the
                # frontend's call settles it (the task is then superseded or cancelled and the
                # check above ends this loop) or the hold runs out and is released.
                if not waiting_on_hold:
                    waiting_on_hold = True
                    self.trace.log(self.now, "task", "delivery_waiting", task_id=rec.task_id, version=rec.version, reason="user_correction_pending")
                await self.clock.sleep(self.caps.tick_ms)
                continue
            plan = self.harness.deliver.plan(self.ctx, rec, waited_ms=self.now - t_ready)
            if plan.action == "wait":
                self.ctx.decide("deliver", "wait", task_id=rec.task_id, version=rec.version, reason=plan.reason, waited_ms=self.now - t_ready)
                await self.clock.sleep(plan.recheck_ms or self.caps.tick_ms)
                continue
            if plan.action == "drop":
                self.ctx.decide("deliver", "drop", task_id=rec.task_id, version=rec.version, reason=plan.reason)
                return
            async with self._delivery_lock:
                async with self._collab:
                    if rec.delivery_hold or rec.status != "completed":
                        continue
                    gap = self._last_delivery_ms is not None and self.now - self._last_delivery_ms < self.caps.tick_ms * 2
                    if not gap:
                        try:
                            self.ledger.mark_delivered(rec.task_id, rec.version, self.now)
                        except LedgerError as exc:
                            self.trace.log(self.now, "task", "delivery_refused", task_id=rec.task_id, version=rec.version, error=str(exc))
                            return
                # another delivery may have gone out while we waited for the lock: re-plan once
                if gap:
                    await self.clock.sleep(self.caps.tick_ms)
                    plan = self.harness.deliver.plan(self.ctx, rec, waited_ms=self.now - t_ready)
                    if plan.action != "deliver":
                        continue
                    async with self._collab:
                        if rec.delivery_hold or rec.status != "completed":
                            continue
                        try:
                            self.ledger.mark_delivered(rec.task_id, rec.version, self.now)
                        except LedgerError as exc:
                            self.trace.log(self.now, "task", "delivery_refused", task_id=rec.task_id, version=rec.version, error=str(exc))
                            return
                self.ctx.decide("deliver", "deliver", task_id=rec.task_id, version=rec.version, reason=plan.reason, channel=plan.channel, waited_ms=self.now - t_ready, payload=plan.payload)
                await self._emit_plan(rec, plan)
                assert rec.result is not None
                async with self._collab:
                    self.memory.record_delivery(rec.task_id, rec.version, rec.result.spoken_answer, self.now)
                    self._last_delivery_ms = self.now
                self.trace.log(self.now, "task", "delivered", task_id=rec.task_id, version=rec.version, waited_ms=self.now - t_ready)
                return

    async def _emit_plan(self, rec: TaskRecord, plan) -> None:
        call_id = str(rec.spec.raw_call.get("call_id", ""))
        if plan.channel == "inject_context" and self.caps.mid_session_context_injection:
            text = plan.inject_text or ("[TASK RESULT] " + str(plan.payload.get("spoken_answer") or plan.payload.get("note") or ""))
            await self._send(FrontendCommand.inject_context(text, "tool", origin="deliver"))
        else:
            await self._send(FrontendCommand.handoff_result(call_id, plan.payload, origin="deliver"))
        t_sent = self.now
        await self._conduct("after_delivery", self.conductor.after_delivery, self.ctx, rec, plan)
        watch = None
        try:
            watch = self.conductor.delivery_watch_ms(self.ctx, rec, plan)
        except Exception as exc:  # noqa: BLE001 - a genome bug must not strand the delivery
            self.trace.log(self.now, "conductor", "hook_error", hook="delivery_watch_ms", error=f"{type(exc).__name__}:{str(exc)[:160]}")
        if watch and plan.action == "deliver":
            self._spawn(self._delivery_watch(rec, t_sent, int(watch)), name=f"watch:{rec.task_id}v{rec.version}")

    async def _delivery_watch(self, rec: TaskRecord, t_sent: int, watch_ms: int) -> None:
        """Conductor: a delivered result the frontend did not start voicing within ``watch_ms``."""
        await self.clock.sleep(watch_ms)
        started = self._last_agent_speech_start_ms
        if started is not None and started >= t_sent:
            return
        self.ctx.decide("conductor", "delivery_silent", task_id=rec.task_id, version=rec.version, silent_ms=self.now - t_sent)
        await self._conduct("on_delivery_silent", self.conductor.on_delivery_silent, self.ctx, rec, self.now - t_sent)

    _CONDUCTOR_COMMANDS = {"request_response", "inject_context", "handoff_result", "interrupt"}

    async def _conduct(self, hook: str, fn, *args) -> None:
        """Run a Conductor hook and send what it returns. Hook exceptions are traced, never fatal;
        command types outside the allowed set are traced and dropped (P1: a hook cannot start a
        task - it has no handoff signal to give the engine). ``interrupt`` is sent but is a P2
        violation the principle check reports."""
        try:
            cmds = fn(*args) or []
        except Exception as exc:  # noqa: BLE001
            self.trace.log(self.now, "conductor", "hook_error", hook=hook, error=f"{type(exc).__name__}:{str(exc)[:160]}")
            return
        for cmd in cmds:
            if not isinstance(cmd, FrontendCommand) or cmd.type not in self._CONDUCTOR_COMMANDS:
                self.trace.log(self.now, "conductor", "command_rejected", hook=hook, cmd=getattr(cmd, "type", type(cmd).__name__))
                continue
            if cmd.origin in ("", "conductor"):
                cmd.origin = "conductor"
                self.ctx.decide("conductor", hook, cmd=cmd.type, instructions=cmd.instructions[:200], text=cmd.text[:200])
            await self._send(cmd)

    # ------------------------------------------------------------------ #
    # plumbing
    # ------------------------------------------------------------------ #
    async def _send(self, cmd: FrontendCommand) -> None:
        cmd.t_ms = self.now
        try:
            cmd = self.guard.check(cmd)
        except GuardViolation as exc:
            self.errors.append({"t_ms": self.now, "guard": str(exc), "cmd": cmd.type})
            self.trace.log(self.now, "guard", "violation", error=str(exc), cmd=cmd.type, origin=cmd.origin)
            return
        self.commands.append(cmd)
        self.trace.log(self.now, "command", cmd.type, origin=cmd.origin, call_id=cmd.call_id, payload=cmd.payload, text=cmd.text, instructions=cmd.instructions[:400])
        await self.frontend.send(cmd)

    def _spawn(self, coro, *, name: str) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        task.add_done_callback(self._report_bg_error)
        return task

    def _report_bg_error(self, task: asyncio.Task) -> None:
        # nothing awaits these tasks: an exception left here would vanish with the task
        if task.cancelled() or task.exception() is None:
            return
        exc = task.exception()
        error = f"{type(exc).__name__}:{str(exc)[:160]}"
        self.errors.append({"t_ms": self.now, "task": task.get_name(), "error": error})
        self.trace.log(self.now, "session", "background_error", task=task.get_name(), error=error)

    async def _preempt_from_user(self, text: str) -> None:
        """The user already changed their mind. Hold the live result so it is not spoken,
        even if the interaction model is slow to call refine or cancel.

        A task still starts only from a handoff (P1). This only holds an in-flight result
        back; what happens to the task is settled by the frontend's own call when it
        arrives. If no call follows, the hold must still end, or the task would sit
        unanswered for the rest of the session:

        * ``cancel``: the worker is stopped now and the task is cancelled after a short
          grace (``preempt_cancel_ms``).
        * ``refine`` / ``replace``: the worker keeps running, so a refine can be steered
          into it and a misjudged aside costs nothing. After ``preempt_hold_ms`` with no
          call, a refined result is delivered as it stands and a replaced one is dropped."""
        intake = self.harness.intake
        kind_fn = getattr(intake, "user_control", None)
        if kind_fn is None:
            return
        # Nothing older than this utterance is running: the classification would be thrown away.
        if not self._older_than_utterance(self.ledger.active_tasks()):
            return
        kind = await self._offload(kind_fn, self.ctx, text, ref={"trigger": "user_turn"})  # off the lock: other handoffs keep moving
        if kind not in {"cancel", "replace", "refine"}:
            return
        async with self._collab:
            active = self._older_than_utterance(self.ledger.active_tasks())
            if not active:
                return
            # A named cancel ("the Beijing search") holds that task only, not every live one.
            # With several tasks live (say, one per agent window) a change of mind holds only
            # the one it names; one that names none of them holds nothing.
            if (kind == "cancel" or len(active) > 1) and hasattr(intake, "best_control_target"):
                pick = await self._offload(intake.best_control_target, self.ctx, text, active, ref={"trigger": "user_turn"})
                active = [pick] if pick is not None else []
            targets = getattr(intake, "control_targets", None)
            held: list[tuple[str, int]] = []
            for rec in active:
                if kind == "cancel" and targets is not None and not await self._offload(targets, self.ctx, text, rec.spec.objective, ref={"trigger": "user_turn", "task_id": rec.task_id}):
                    continue
                rec.delivery_hold = True
                if kind == "cancel":
                    self._cancel_bg_for(rec)
                self._hold_epoch += 1
                self._holds[(rec.task_id, rec.version)] = self._hold_epoch
                held.append((rec.task_id, rec.version, self._hold_epoch))
                self.trace.log(self.now, "task", "delivery_held", task_id=rec.task_id, version=rec.version, reason=kind, objective=rec.spec.objective[:160])
            if held:
                self._spawn(self._resolve_hold(kind, held, text=text, began=int(getattr(self.ctx.memory, "user_turn_start_ms", self.now))), name="preempt-hold")

    def _older_than_utterance(self, records) -> list[TaskRecord]:
        """A task this same utterance started (the frontend often calls before the transcript
        lands) is what the user asked for, not what they are changing."""
        began = int(getattr(self.ctx.memory, "user_turn_start_ms", -10_000))
        if began <= -10_000:
            return list(records)  # the frontend reports no speech onsets
        return [r for r in records if r.accepted_ms < began]

    async def _resolve_hold(self, kind: str, held: list[tuple[str, int, int]], *, text: str = "", began: int = 0) -> None:
        """End a preemptive hold that no frontend call settled."""
        cfg = getattr(self.harness.intake, "cfg", None) or {}
        grace = {"cancel": int(cfg.get("preempt_cancel_ms", 2500)), "replace": int(cfg.get("preempt_replace_ms", 4000))}.get(kind, int(cfg.get("preempt_hold_ms", 8000)))
        dropped = False
        unsent = ""  # the window a refine was meant for, when the frontend never called
        unsent_rec: TaskRecord | None = None
        await self.clock.sleep(grace)
        registry = self.ctx.extra.get("agent_windows")
        async with self._collab:
            for tid, ver, epoch in held:
                if self._holds.get((tid, ver)) != epoch:
                    continue  # a later utterance renewed the hold; its own timer decides
                self._holds.pop((tid, ver), None)
                rec = self.ledger._records.get((tid, ver))
                if rec is None or not rec.active or not rec.delivery_hold:
                    continue
                if self.ledger._current_version.get(tid) != ver:
                    continue  # a refine or replace already took over this task
                if kind == "cancel":
                    self.ledger.cancel(tid, self.now, reason="user_preempt")
                    self._cancel_bg_for(rec)
                    self.trace.log(self.now, "task", "preempt_cancel", task_id=tid, version=ver)
                elif kind == "replace" and registry is not None and registry.for_task(tid) is not None:
                    # An agent window's work is kept unless a call stops it. "Add Tetris in the
                    # 2048 window" reads as dropping the snake game in the other one; it is not.
                    rec.delivery_hold = False
                    self.trace.log(self.now, "task", "hold_released", task_id=tid, version=ver, held_for=kind, reason="agent_window_kept", after_ms=grace)
                elif kind == "replace":
                    # the user dismissed this outcome; speaking it later would answer a
                    # question they withdrew
                    self.ledger.cancel(tid, self.now, reason="user_replaced")
                    self._cancel_bg_for(rec)
                    self.trace.log(self.now, "task", "preempt_dropped", task_id=tid, version=ver, held_for=kind, after_ms=grace)
                    dropped = True
                else:
                    rec.delivery_hold = False
                    self.trace.log(self.now, "task", "hold_released", task_id=tid, version=ver, held_for=kind, reason="no_followup_call", after_ms=grace)
                    win = registry.for_task(tid) if registry is not None else None
                    if kind == "refine" and win is not None:
                        unsent, unsent_rec = win.display, rec
            asked = any(r.accepted_ms >= began for r in self.ledger.active_tasks())
        # The user has already moved on to a new utterance; nudging for the earlier words
        # would only cause a duplicate acknowledgement (e.g. "Checking." followed by "Sure, checking.").
        moved_on = self.memory.user_speaking or int(getattr(self.memory, "user_turn_start_ms", began)) > began
        if moved_on and (dropped or unsent):
            self.trace.log(self.now, "task", "nudge_skipped", reason="user_moved_on", text=text[:160])
            return
        if kind == "refine" and unsent and text and not asked and self._last_call_ms < began and await self._names_task(text, unsent_rec) and await self._asks_for_work(text):
            # Observed on realtime models: the user asks to update a specific window (e.g. "add a
            # feature to window 2's 2048 game") and the frontend omits the tool call; nudge it now.
            nudge = str(cfg.get("refine_nudge") or 'The user asked for a change to {window}: "{text}". No tool was called for it, so it was not handed on. Call refine_task now with window set to that window, then say one short line.')
            self.trace.log(self.now, "task", "refine_nudged", text=text[:160], window=unsent)
            await self._send(FrontendCommand.request_response(nudge.replace("{text}", text[:300]).replace("{window}", unsent), origin="hold"))
            return
        if dropped and text and not asked and await self._asks_for_work(text):
            # the user asked for something else and the frontend never handed it on (it was
            # busy speaking): ask it to, so the new request is not silently lost
            nudge = str(cfg.get("replace_nudge") or 'The user just changed their mind: "{text}". The earlier task is stopped; do not mention its result. If this asks for new work, call spawn_task now with it; otherwise answer briefly.')
            self.trace.log(self.now, "task", "replace_nudged", text=text[:160])
            await self._send(FrontendCommand.request_response(nudge.replace("{text}", text[:300]), origin="hold"))

    async def _names_task(self, text: str, rec: TaskRecord | None) -> bool:
        """Whether the utterance names this task (its window, topic, or subject). A generic
        remark such as "let the background agent do it" names no specific window, so nudging
        it onto whichever window was held would invent a change."""
        intake = self.harness.intake
        pieces_of = getattr(intake, "content_pieces", None)
        ask = getattr(intake, "ask", None)
        if rec is None or pieces_of is None or ask is None:
            return True
        pieces = pieces_of(text)
        if not pieces:
            return False
        from duplexagent.harness.intake import task_line

        line = task_line(self.ctx, rec)
        verdict = await self._offload(lambda: ask(self.ctx, "targets", user=text[:400], task=line[:400]), ref={"trigger": "refine_nudge"})
        if verdict.value is not None:
            return bool(verdict.value)
        # no judgment: unlike a call the frontend made, nothing here stands unless the words name it
        return any(p.lower() in line.lower() for p in pieces)

    async def _asks_for_work(self, text: str) -> bool:
        """Whether an unanswered utterance actually requests new work rather than complaining
        or asking about earlier work (e.g. "why is it the snake game again?" is not a build request)."""
        intake = self.harness.intake
        ask = getattr(intake, "ask", None)
        if ask is None:
            return True
        strip = getattr(intake, "strip_lead_in", None)
        rest = strip(text) if strip is not None else text
        if rest is None:
            return False  # nothing but "never mind"
        verdict = await self._offload(lambda: ask(self.ctx, "idle", user=rest[:400], call=rest[:400], recent=[]), ref={"trigger": "replace_nudge"})
        self.trace.log(self.now, "task", "nudge_check", value=verdict.value, source=verdict.source)
        return verdict.value in (None, "request")

    def _cancel_bg_for(self, rec: TaskRecord | None) -> None:
        if rec is None:
            return
        suffix = f":{rec.task_id}v{rec.version}"
        steered = self._steered.get(rec.task_id)
        for t in list(self._bg):
            name = t.get_name()
            if not name.startswith("worker:"):
                continue
            # a steered execution keeps its first version's task name and answers for the latest
            if name.endswith(suffix) or (steered is not None and steered.version == rec.version and name.startswith(f"worker:{rec.task_id}v")):
                t.cancel()
        if steered is not None and steered.version == rec.version:
            self._steered.pop(rec.task_id, None)
