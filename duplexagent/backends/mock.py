"""Scripted backend for the simulator and tests.

Behaviour is controlled per task by a ``MockBackendScript``:
  latency_ms      how long the "reasoning" takes (virtual time)
  answer          spoken_answer to return (default: echoes the objective)
  fail            return an error instead
  partials        interim strings emitted at fractions of the latency
The simulator sets the script per scenario; unknown objectives fall back to
``default_latency_ms`` and a generic answer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from duplexagent.backends.base import PartialCallback
from duplexagent.core.clock import Clock
from duplexagent.harness.base import WorkerRequest


@dataclass
class MockBackendScript:
    latency_ms: int = 1500
    answer: str | None = None
    summary: str = ""
    fail: bool = False
    error: str = "backend_unavailable"
    partials: list[str] = field(default_factory=list)
    match: str = ""  # substring of the objective this script applies to ("" = default)


class MockBackend:
    name = "mock"

    def __init__(self, clock: Clock, scripts: list[MockBackendScript] | None = None, *, default_latency_ms: int = 1500) -> None:
        self.clock = clock
        self.scripts = scripts or []
        self.default_latency_ms = default_latency_ms
        self.calls: list[dict[str, Any]] = []

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "scripts": len(self.scripts), "default_latency_ms": self.default_latency_ms}

    def set_scripts(self, scripts: list[MockBackendScript]) -> None:
        self.scripts = list(scripts)

    def _pick(self, objective: str) -> MockBackendScript:
        low = objective.lower()
        specific = [s for s in self.scripts if s.match and s.match.lower() in low]
        if specific:
            return specific[0]
        default = [s for s in self.scripts if not s.match]
        return default[0] if default else MockBackendScript(latency_ms=self.default_latency_ms)

    async def run(self, request: WorkerRequest, *, on_partial: PartialCallback | None = None) -> dict[str, Any]:
        user_msg = next((m["content"] for m in request.messages if m["role"] == "user"), "")
        objective = user_msg.split("\n", 1)[0].replace("Task:", "").strip()
        # a script is matched on everything the worker was given about the task: a refined
        # request carries the correction first and the request it corrects after it
        script = self._pick(request.objective or user_msg)
        self.calls.append({"t_ms": self.clock.now_ms(), "objective": objective, "script": script.match or "default", "route": request.route, "task_id": request.task_id, "version": request.version})
        total = script.latency_ms
        if script.partials and on_partial is not None:
            step = max(total // (len(script.partials) + 1), 1)
            for p in script.partials:
                await self.clock.sleep(step)
                await on_partial(p)
            await self.clock.sleep(total - step * len(script.partials))
        else:
            await self.clock.sleep(total)
        if script.fail:
            return {"error": script.error, "content": ""}
        answer = script.answer if script.answer is not None else f"Here is the result for: {objective[:80]}."
        body = {"spoken_answer": answer, "summary": script.summary or answer[:80], "reasoning": "mock", "confidence": 0.9, "sources": []}
        return {"content": json.dumps(body), "tool_calls": [], "usage": {"mock": True}}
