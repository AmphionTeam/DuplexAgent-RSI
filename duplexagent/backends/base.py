"""Backend transport: executes a WorkerRequest and returns a raw response dict
``{"content": str|dict, "tool_calls": [...], "error": str, "usage": {...}}``.

Backends are protected infrastructure; the *Worker* module decides what they
see. The session needs one method, ``run``. A backend may offer more:

``on_partial``      ``run`` may stream interim text (what an agent is doing right now);
                    Hold can quote the latest one in a spoken progress update.
``accepts_events``  True: ``run`` also takes ``on_event(kind, **data)`` for structured
                    events (a tool call, a file change). They are traced under the task.
``steer``           ``async steer(task_id, request) -> bool``. Offered a refine while the
                    task's execution is still running. True: the execution took the
                    correction and keeps going; the session commits its result under the
                    new version. False or absent: the session cancels and restarts.
``describe``        a dict for the session-start trace row. No secrets.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Protocol

from duplexagent.harness.base import WorkerRequest

PartialCallback = Callable[[str], Awaitable[None]]
EventCallback = Callable[..., Awaitable[None]]


class Backend(Protocol):
    name: str

    async def run(self, request: WorkerRequest, *, on_partial: PartialCallback | None = None) -> dict[str, Any]: ...


class ToolExecutor(Protocol):
    async def __call__(self, name: str, arguments: dict[str, Any]) -> str: ...
