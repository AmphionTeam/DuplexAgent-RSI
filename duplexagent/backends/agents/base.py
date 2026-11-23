"""The coding-agent port.

A coding agent is a program that takes a task in words, works in a directory for
seconds to minutes, and ends with a message. The harness needs four things from it:

* run one task in a workspace and return its final message,
* say what it is doing while it works (events), so the voice side can report progress
  from what is really happening and the trace shows each step,
* stop at once when the task is cancelled or replaced,
* take a correction without losing its work: ``continue`` the same task in the same
  workspace (and the same agent session where the agent can resume one), or, where an
  agent accepts input mid-run, ``steer`` the running execution.

``AgentBackend`` adapts any ``CodingAgent`` to the worker ``Backend`` protocol.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from duplexagent.harness.base import WorkerRequest

PartialCallback = Callable[[str], Awaitable[None]]
EventCallback = Callable[..., Awaitable[None]]


@dataclass
class AgentEvent:
    """One step of an agent run, normalised across CLIs.

    ``kind``: ``session`` (id to resume later), ``message`` (assistant text), ``tool``
    (a command, an edit, a search), ``result`` (final message), ``error``, ``usage``."""

    kind: str
    text: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentTask:
    task_id: str
    version: int
    prompt: str
    system: str = ""
    workspace: Path | None = None
    resume: str = ""  # agent session id of the earlier version of this task
    model: str = ""
    timeout_s: float = 600.0


@dataclass
class AgentResult:
    ok: bool
    text: str = ""  # the agent's final message
    error: str = ""
    session: str = ""
    events: int = 0
    tools: list[dict[str, Any]] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    returncode: int | None = None
    seconds: float = 0.0


class CodingAgent(Protocol):
    name: str

    def describe(self) -> dict[str, Any]: ...

    async def run(self, task: AgentTask, on_event: Callable[[AgentEvent], Awaitable[None]] | None = None) -> AgentResult: ...

    async def steer(self, task_id: str, text: str) -> bool:
        """Give a running execution a correction. False when this agent cannot take one mid-run."""
        ...


_TRANSIENT = re.compile(r"ETIMEDOUT|ECONNRESET|ECONNREFUSED|EAI_AGAIN|ENOTFOUND|\[unavailable\]|socket hang up|network error|rate.?limit|\b(429|502|503|504)\b", re.I)
_SPOKEN = re.compile(r"^\s*SPOKEN\s*[:：]\s*(.+?)\s*$", re.I | re.M)


def spoken_from(text: str, max_words: int = 60) -> str:
    """What the assistant should say: the agent's ``SPOKEN:`` line, else its last paragraph."""
    hits = _SPOKEN.findall(text or "")
    if hits:
        return hits[-1].strip().strip("`*_ ")
    paras = [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]
    if not paras:
        return ""
    last = re.sub(r"[`*_#>]+", "", paras[-1])
    last = " ".join(ln.strip(" -") for ln in last.splitlines() if ln.strip())
    words = last.split()
    return " ".join(words[:max_words])


class AgentBackend:
    """Runs ``route == "agent"`` worker requests on coding agents, one window per conversation.

    A window (``windows.AgentWindow``) is one agent session in one directory. A new task
    opens a window with its own workspace unless the request names one
    (``request.agent["window"]``); a refine arrives as the next version of the same task and
    continues that task's window, so the agent keeps its session and its files. A task sent
    to an existing window resumes that window's session. ``cwd`` pins every new window to
    one existing directory instead (work on a repo).

    ``agent`` is one ``CodingAgent`` or a name -> agent mapping, the first being the default;
    ``request.agent["agent"]`` picks another by name."""

    accepts_events = True

    def __init__(
        self,
        agent: CodingAgent | dict[str, CodingAgent],
        *,
        workspace_root: str | Path = "runs/workspaces",
        cwd: str | Path | None = None,
        progress_every_s: float = 4.0,
        windows: Any = None,
    ) -> None:
        from duplexagent.backends.agents.windows import WindowRegistry

        self.agents: dict[str, CodingAgent] = dict(agent) if isinstance(agent, dict) else {agent.name: agent}
        if not self.agents:
            raise ValueError("AgentBackend needs at least one agent")
        self.agent = next(iter(self.agents.values()))
        self.name = f"agent:{'+'.join(self.agents)}"
        self.workspace_root = Path(workspace_root)
        self.cwd = Path(cwd) if cwd else None
        self.progress_every_s = progress_every_s
        self.windows = windows if isinstance(windows, WindowRegistry) else WindowRegistry(windows)
        self._locks: dict[int, Any] = {}
        self.runs: list[dict[str, Any]] = []

    def describe(self) -> dict[str, Any]:
        others = {n: a.describe() for n, a in self.agents.items() if a is not self.agent}
        return {"name": self.name, **self.agent.describe(), "workspace": str(self.cwd or self.workspace_root), "windows": len(self.windows.windows), **({"others": others} if others else {})}

    def context_extra(self) -> dict[str, Any]:
        """What the harness modules may read about this backend (``ctx.extra``)."""
        return {"agent_windows": self.windows, "agents": list(self.agents)}

    def workspace_for(self, task_id: str) -> Path:
        if self.cwd is not None:
            return self.cwd
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", task_id) or "task"
        return self.workspace_root / safe

    def agent_named(self, name: str) -> CodingAgent | None:
        from duplexagent.backends.agents.cli import ALIASES

        key = ALIASES.get((name or "").strip().lower(), (name or "").strip().lower())
        return self.agents.get(key)

    def window_for(self, request: WorkerRequest) -> Any:
        """The window this request runs in: the task's own on a refine, the one the user
        named, the newest one on ``continue``, else a new window."""
        hint = request.agent or {}
        task_id = request.task_id or "task"
        named_agent = self.agent_named(str(hint.get("agent") or ""))
        if request.version > 1:
            w = self.windows.for_task(task_id)
            if w is not None:
                return w
        asked = str(hint.get("window") or "").strip()
        w = None
        if asked and asked.lower() not in ("new", "新", "新窗口"):
            w = self.windows.find(asked, agent=named_agent.name if named_agent else "")
        if w is None and hint.get("continue") and asked.lower() not in ("new", "新", "新窗口"):
            w = self.windows.latest(named_agent.name if named_agent else "")
        if w is None:
            agent = named_agent or self.agent
            w = self.windows.open(agent=agent.name, workspace=self.workspace_for(task_id), title=request.objective)
        self.windows.bind(task_id, w)
        return w

    async def steer(self, task_id: str, request: WorkerRequest) -> bool:
        text = next((str(m.get("content") or "") for m in request.messages if m.get("role") == "user"), request.objective)
        w = self.windows.for_task(task_id)
        agent = self.agents.get(w.agent) if w is not None else self.agent
        return bool(agent is not None and await agent.steer(task_id, text))

    async def run(self, request: WorkerRequest, *, on_partial: PartialCallback | None = None, on_event: EventCallback | None = None) -> dict[str, Any]:
        w = self.window_for(request)
        agent = self.agents.get(w.agent)
        if agent is None:
            return {"error": f"agent_not_available:{w.agent}", "content": "", "agent": {"name": w.agent, "window": w.view()}}
        lock = self._locks.setdefault(w.n, asyncio.Lock())
        async with lock:  # one run at a time per agent session
            return await self._run_in(w, agent, request, on_partial, on_event)

    async def _run_in(self, w: Any, agent: CodingAgent, request: WorkerRequest, on_partial: PartialCallback | None, on_event: EventCallback | None) -> dict[str, Any]:
        workspace = Path(w.workspace)
        workspace.mkdir(parents=True, exist_ok=True)
        system = next((str(m.get("content") or "") for m in request.messages if m.get("role") == "system"), "")
        user = next((str(m.get("content") or "") for m in request.messages if m.get("role") == "user"), request.objective)
        task = AgentTask(
            task_id=request.task_id or "task",
            version=request.version,
            prompt=user,
            system=system,
            workspace=workspace,
            resume=w.session,
            model=request.model if agent is self.agent else "",
            timeout_s=max(request.timeout_ms / 1000.0, 1.0),
        )
        self.windows.started(w, task_id=task.task_id, version=task.version, prompt=user, request=request.objective)
        if on_event is not None:
            await on_event("agent.window", text=w.name, status="resume" if task.resume else "new", name=w.agent, path=str(workspace))
        last_spoken = 0.0
        tools: list[dict[str, Any]] = []

        async def relay(ev: AgentEvent) -> None:
            nonlocal last_spoken
            if ev.kind == "session" and ev.text and ev.text != w.session:
                w.session = ev.text  # kept at once: a run cut off by a correction is resumed from it
                self.windows.save()
            if ev.kind == "tool":
                tools.append({"name": str(ev.data.get("name") or "tool"), "arguments": ev.data.get("input") or {}, "summary": ev.text[:200]})
            if on_event is not None:
                await on_event(f"agent.{ev.kind}", text=ev.text[:400], **{k: v for k, v in ev.data.items() if k in ("name", "path", "command", "status")})
            if on_partial is not None and ev.kind == "tool" and ev.text:
                now = time.monotonic()
                if now - last_spoken >= self.progress_every_s:  # a tool burst is one spoken update, not twenty
                    last_spoken = now
                    await on_partial(ev.text[:160])

        try:
            result = await agent.run(task, relay)
            if not result.ok and not tools and _TRANSIENT.search(result.error or ""):
                if on_event is not None:  # measured: cursor-agent "[unavailable] read ETIMEDOUT" before any step
                    await on_event("agent.retry", text=(result.error or "")[:200], name=w.agent)
                result = await agent.run(replace(task, resume=w.session), relay)
        except BaseException:
            self.windows.finished(w, ok=False, session=w.session, error="stopped")
            raise
        spoken = spoken_from(result.text) if result.ok else ""
        self.windows.finished(w, ok=result.ok, session=result.session, spoken=spoken, error=result.error, files=result.files)
        self.runs.append({"task_id": task.task_id, "version": task.version, "ok": result.ok, "seconds": result.seconds, "resumed": bool(task.resume), "events": result.events, "window": w.n})
        meta = {"name": agent.name, "workspace": str(workspace), "session": result.session, "resumed": bool(task.resume), "returncode": result.returncode, "seconds": result.seconds, "events": result.events, "files": result.files[:40], "window": w.view()}
        if not result.ok:
            # A run that failed or was cut off has no result to speak: whatever text it had
            # produced was a step, not a conclusion. It stays in the trace for diagnosis.
            meta["last_text"] = result.text.strip()[-300:]
            return {"error": result.error or "agent_failed", "content": "", "tool_calls": tools[:40], "agent": meta}
        body = {"spoken_answer": spoken, "summary": result.text.strip()[:300]}
        return {"content": json.dumps(body, ensure_ascii=False), "tool_calls": tools[:40], "agent": meta}
