"""The default backend: one text model and one coding agent.

The Worker module decides per task where it goes (``worker.route``) and builds the
request for that route; this backend only dispatches it.

    route == "llm"     the text model, with the skill tools
    route == "agent"   the coding agent, in the task's workspace

When a task is routed to the agent and none is installed, the text model answers
instead and is told the truth: it cannot create or run anything here, so it must say
so and help in words. The substitution is recorded on the result (``route_fallback``)
and therefore in the trace.
"""

from __future__ import annotations

from typing import Any

from duplexagent.backends.base import EventCallback, PartialCallback
from duplexagent.harness.base import WorkerRequest

_NO_AGENT_SYSTEM = """You are the text backend of a real-time voice assistant. The user asked for software work that requires a coding agent, but no coding agent is installed on this machine. You cannot create, modify, or run any file or program here, and you must never state or imply that you did.

State in one short sentence that you cannot build or run it here, then offer the most useful help you can in words (the approach in one or two sentences, or a direct answer if applicable).

Return ONLY one JSON object: {"spoken_answer": "<what the assistant should say, under MAX_WORDS words, plain speech with no markdown or code>", "summary": "<one-line summary>"}"""


class RoutedBackend:
    accepts_events = True

    def __init__(self, llm: Any, agent: Any | None = None) -> None:
        self.llm = llm
        self.agent = agent
        self.name = f"routed({getattr(llm, 'name', 'llm')}+{getattr(agent, 'name', 'no-agent')})"
        self._on_agent: set[str] = set()  # task ids whose current execution runs on the agent

    def describe(self) -> dict[str, Any]:
        def one(b: Any) -> dict[str, Any] | None:
            if b is None:
                return None
            d = getattr(b, "describe", None)
            return d() if callable(d) else {"name": getattr(b, "name", type(b).__name__)}

        return {"name": self.name, "llm": one(self.llm), "agent": one(self.agent)}

    def context_extra(self) -> dict[str, Any]:
        fn = getattr(self.agent, "context_extra", None)
        return fn() if callable(fn) else {}

    async def steer(self, task_id: str, request: WorkerRequest) -> bool:
        steer = getattr(self.agent, "steer", None)
        if task_id not in self._on_agent or request.route != "agent" or steer is None:
            return False
        return bool(await steer(task_id, request))

    async def run(self, request: WorkerRequest, *, on_partial: PartialCallback | None = None, on_event: EventCallback | None = None) -> dict[str, Any]:
        if request.route == "agent" and self.agent is not None:
            self._on_agent.add(request.task_id)
            try:
                raw = await self._call(self.agent, request, on_partial, on_event)
            finally:
                self._on_agent.discard(request.task_id)
            raw.setdefault("route", "agent")
            return raw
        if request.route == "agent":
            if on_event is not None:
                await on_event("route.fallback", status="no_agent_installed")
            raw = await self._call(self.llm, self._without_agent(request), on_partial, on_event)
            raw["route"] = "llm"
            raw["route_fallback"] = "no_agent_installed"
            return raw
        raw = await self._call(self.llm, request, on_partial, on_event)
        raw.setdefault("route", "llm")
        return raw

    @staticmethod
    async def _call(backend: Any, request: WorkerRequest, on_partial: PartialCallback | None, on_event: EventCallback | None) -> dict[str, Any]:
        if getattr(backend, "accepts_events", False):
            return await backend.run(request, on_partial=on_partial, on_event=on_event)
        return await backend.run(request, on_partial=on_partial)

    @staticmethod
    def _without_agent(request: WorkerRequest) -> WorkerRequest:
        user = next((str(m.get("content") or "") for m in request.messages if m.get("role") == "user"), f"Task: {request.objective}")
        system = _NO_AGENT_SYSTEM.replace("MAX_WORDS", "60")
        if request.language == "zh":
            system += "\nAnswer in Chinese."
        return request.model_copy(update={"route": "llm", "model": "", "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}], "tools": [], "timeout_ms": min(request.timeout_ms, 60_000), "stream_partials": False})
