"""Shared test rig: a real ``HarnessSession`` on a virtual clock, a recording frontend,
a scripted decision transport and a mock (or supplied) backend."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from duplexagent.backends.mock import MockBackend, MockBackendScript
from duplexagent.core.capabilities import FrontendCapabilities
from duplexagent.core.clock import VirtualClock
from duplexagent.core.events import FrontendCommand, FrontendEvent, HandoffSignal
from duplexagent.core.session import HarnessSession
from duplexagent.core.trace import TraceLogger
from duplexagent.decisions import DecisionEngine, ScriptedTransport
from duplexagent.harness import DEFAULT_GENOME, load_harness


class RecordingFrontend:
    def __init__(self, **caps: Any) -> None:
        self.capabilities = FrontendCapabilities(name="test", mid_session_context_injection=True, **caps)
        self.sent: list[FrontendCommand] = []

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def send(self, cmd: FrontendCommand) -> None:
        self.sent.append(cmd)


class Rig:
    def __init__(self, *, answers: dict[str, Any] | None = None, backend: Any | None = None, scripts: list[MockBackendScript] | None = None, genome: Any = None, transport: Any | None = None, **caps: Any) -> None:
        self.clock = VirtualClock()
        self.frontend = RecordingFrontend(**caps)
        self.transport = transport or ScriptedTransport(answers or {})
        self.backend = backend or MockBackend(self.clock, scripts or [MockBackendScript(latency_ms=2000)])
        self.trace = TraceLogger(None, session_id="test")
        self.harness = load_harness(genome or DEFAULT_GENOME)
        self.session = HarnessSession(self.harness, self.frontend, self.backend, clock=self.clock, trace=self.trace, decisions=DecisionEngine(self.transport))
        self._calls = 0

    async def start(self) -> "Rig":
        await self.session.start()
        return self

    @property
    def now(self) -> int:
        return self.clock.now_ms()

    @property
    def ledger(self):
        return self.session.ledger

    async def settle(self) -> None:
        for _ in range(20):
            await asyncio.sleep(0)

    async def advance(self, ms: int) -> None:
        await self.settle()
        await self.clock.advance_to(self.now + ms)
        await self.settle()

    async def say(self, text: str, *, speak_ms: int = 600) -> None:
        """One user utterance: speech start, speech stop, final transcript."""
        await self.session.on_event(FrontendEvent(type="user_speech_started", t_ms=self.now))
        await self.advance(speak_ms)
        await self.session.on_event(FrontendEvent(type="user_speech_stopped", t_ms=self.now))
        await self.session.on_event(FrontendEvent.user_transcript(self.now, text))
        await self.settle()

    async def call(self, name: str, **arguments: Any) -> str:
        """The frontend model opens a delegation call."""
        self._calls += 1
        call_id = f"call_{self._calls}"
        await self.session.on_event(FrontendEvent.handoff_event(self.now, HandoffSignal(call_id=call_id, name=name, arguments=arguments)))
        await self.settle()
        return call_id

    def rows(self, stream: str | None = None, kind: str | None = None) -> list[dict[str, Any]]:
        return self.trace.select(stream, kind)

    def decisions(self, decision: str | None = None) -> list[dict[str, Any]]:
        return [r for r in self.rows("jev", "decision") if decision is None or r["decision"] == decision]

    def sent(self, type_: str | None = None, origin: str | None = None) -> list[FrontendCommand]:
        return [c for c in self.frontend.sent if (type_ is None or c.type == type_) and (origin is None or c.origin == origin)]

    async def close(self) -> None:
        await self.session.close()


@pytest.fixture
async def rig_factory():
    made: list[Rig] = []

    async def make(**kw: Any) -> Rig:
        r = await Rig(**kw).start()
        made.append(r)
        return r

    yield make
    for r in made:
        await r.close()
