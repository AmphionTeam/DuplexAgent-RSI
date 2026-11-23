"""DeepSeek Harness desktop as the coding agent: each window is a DSH conversation the user can see.

The DSH plugin ``@local/duplexagent-dsh-voice`` (``integrations/dsh-voice``) runs inside the
DSH host and is the only place that can create, prompt and cancel a DSH Session. It serves a
token-protected bridge on localhost; this agent talks to that bridge:

    POST /run      {text, sessionId?, cwd?, requestId, mode: queue|steer, open}  -> {sessionId, requestId}
    GET  /events   ?sessionId&requestId&after&wait_ms   -> {events, cursor, done, result}
    POST /cancel   {sessionId}
    GET  /sessions                                      -> the user's DSH conversations

A run is one prompt into a Session and ends at the end of the Turn that took it. A correction
while it runs is a real steer (``agent.steer`` in DSH: the message joins the running Turn),
so the work is not restarted. Cancel stops the running Turn and keeps the conversation.

The bridge address and token come from ``DUPLEX_DSH_BRIDGE`` / ``DUPLEX_DSH_TOKEN`` or the file
the plugin writes (``~/.duplexagent/dsh-bridge.json``).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from duplexagent.backends.agents.base import AgentEvent, AgentResult, AgentTask
from duplexagent.backends.agents.cli import describe_tool

BRIDGE_FILE = Path("~/.duplexagent/dsh-bridge.json")


def bridge_config(env: Any = None) -> tuple[str, str]:
    """(url, token) of the running plugin's bridge; ``("", "")`` when there is none."""
    env = os.environ if env is None else env
    url = str(env.get("DUPLEX_DSH_BRIDGE", "") or "").strip()
    token = str(env.get("DUPLEX_DSH_TOKEN", "") or "").strip()
    path = Path(str(env.get("DUPLEX_DSH_BRIDGE_FILE", "") or BRIDGE_FILE)).expanduser()
    if (not url or not token) and path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if _alive(data.get("pid")):
                url = url or str(data.get("url") or "")
                token = token or str(data.get("token") or "")
        except (OSError, ValueError):
            pass
    return url.rstrip("/"), token


def _alive(pid: Any) -> bool:
    """A bridge file left behind by a crashed DSH must not look like a running plugin."""
    if not pid:
        return True
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, OverflowError):
        return True
    return True


class DshAppAgent:
    """``CodingAgent`` over the DSH desktop app. ``cwd`` pins new conversations to one
    directory (default: DSH's own default); the window's workspace is not used, because a DSH
    conversation lives in the user's DSH project, not in a scratch directory."""

    name = "dsh-app"

    def __init__(self, *, url: str = "", token: str = "", cwd: str = "", poll_s: float = 20.0) -> None:
        env_url, env_token = bridge_config()
        self.url = (url or env_url).rstrip("/")
        self.token = token or env_token
        self.cwd = cwd or os.environ.get("DUPLEX_DSH_CWD", "").strip()
        self.poll_s = poll_s
        self._running: dict[str, str] = {}  # task_id -> DSH session id

    @property
    def available(self) -> bool:
        return bool(self.url and self.token)

    def describe(self) -> dict[str, Any]:
        return {"agent": self.name, "bridge": self.url or "(no plugin running)", "cwd": self.cwd or "(DSH default)", "resume": True, "steer": True}

    def _headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.token}"}

    async def _post(self, client: httpx.AsyncClient, path: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await client.post(f"{self.url}{path}", json=body, headers=self._headers())
        data = r.json() if r.content else {}
        if r.status_code >= 400 or not data.get("ok", False):
            raise RuntimeError(f"dsh_bridge_{r.status_code}:{str(data.get('error') or '')[:200]}")
        return data

    async def sessions(self) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            r = await client.get(f"{self.url}/sessions", headers=self._headers())
            return list((r.json() or {}).get("sessions") or [])

    async def run(self, task: AgentTask, on_event: Callable[[AgentEvent], Awaitable[None]] | None = None) -> AgentResult:
        t0 = time.monotonic()
        if not self.available:
            return AgentResult(ok=False, error="dsh_app_not_running: open DeepSeek Harness with the duplexagent-dsh-voice plugin")
        request_id = str(uuid.uuid4())
        text = task.prompt if not task.system else f"{task.prompt}\n\n---\n{task.system}"
        body: dict[str, Any] = {"text": text, "requestId": request_id, "mode": "queue", "open": True}
        if task.resume:
            body["sessionId"] = task.resume
        elif self.cwd:
            body["cwd"] = self.cwd
        n, tools, final, session = 0, [], "", task.resume
        # trust_env=False: the bridge is on localhost and must never go through an HTTP proxy
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.poll_s + 10), trust_env=False) as client:
            try:
                try:
                    opened = await self._post(client, "/run", body)
                except RuntimeError:
                    if not task.resume:
                        raise
                    # the user closed that DSH conversation: continue in a new one
                    body.pop("sessionId", None)
                    if self.cwd:
                        body["cwd"] = self.cwd
                    opened = await self._post(client, "/run", body)
                session = str(opened.get("sessionId") or session)
                self._running[task.task_id] = session
                if on_event is not None:
                    await on_event(AgentEvent("session", text=session))
                cursor = 0
                deadline = t0 + task.timeout_s
                while True:
                    if time.monotonic() > deadline:
                        await self._post(client, "/cancel", {"sessionId": session})
                        return AgentResult(ok=False, error="timeout", session=session, events=n, tools=tools, seconds=time.monotonic() - t0)
                    r = await client.get(f"{self.url}/events", params={"sessionId": session, "requestId": request_id, "after": cursor, "wait_ms": int(self.poll_s * 1000)}, headers=self._headers())
                    data = r.json()
                    if r.status_code >= 400 or not data.get("ok", False):
                        return AgentResult(ok=False, error=f"dsh_bridge_{r.status_code}:{str(data.get('error') or '')[:200]}", session=session, events=n, seconds=time.monotonic() - t0)
                    cursor = int(data.get("cursor") or cursor)
                    for ev in data.get("events") or []:
                        n += 1
                        mapped = _event(ev)
                        if mapped is None:
                            continue
                        if mapped.kind == "tool":
                            tools.append({"name": mapped.data.get("name"), "summary": mapped.text})
                        if mapped.kind == "message" and mapped.text.strip():
                            final = mapped.text
                        if on_event is not None:
                            await on_event(mapped)
                    if data.get("done"):
                        res = data.get("result") or {}
                        reason = str(res.get("reason") or "")
                        final = str(res.get("text") or final)
                        ok = reason == "completed"
                        return AgentResult(ok=ok, text=final, error="" if ok else f"dsh_turn_{reason or 'unknown'}", session=session, events=n, tools=tools, seconds=time.monotonic() - t0)
            except asyncio.CancelledError:
                # the user cancelled or corrected the task: stop the DSH Turn, keep the conversation
                if session:
                    try:
                        async with httpx.AsyncClient(timeout=5, trust_env=False) as c2:
                            await self._post(c2, "/cancel", {"sessionId": session})
                    except Exception:  # noqa: BLE001 - the plugin may already be gone
                        pass
                raise
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                return AgentResult(ok=False, error=f"{type(exc).__name__}: {str(exc)[:200]}", session=session, events=n, tools=tools, seconds=time.monotonic() - t0)
            finally:
                self._running.pop(task.task_id, None)

    async def steer(self, task_id: str, text: str) -> bool:
        """The correction joins the running DSH Turn. False when nothing runs (the harness
        then cancels and resumes)."""
        session = self._running.get(task_id)
        if not session or not self.available:
            return False
        try:
            async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                data = await self._post(client, "/run", {"sessionId": session, "text": text, "requestId": str(uuid.uuid4()), "mode": "steer", "open": False})
            return bool(data.get("steered"))
        except (httpx.HTTPError, RuntimeError, ValueError):
            return False


def _event(ev: dict[str, Any]) -> AgentEvent | None:
    """A bridge event (already reduced by the plugin) as an ``AgentEvent``."""
    kind = ev.get("type")
    if kind == "tool":
        name = str(ev.get("name") or "tool")
        return AgentEvent("tool", text=describe_tool(name, ev.get("arguments") or {}), data={"name": name, "input": ev.get("arguments") or {}})
    if kind == "text":
        return AgentEvent("message", text=str(ev.get("text") or ""))
    if kind == "tool_result" and ev.get("error"):
        return AgentEvent("error", text=str(ev.get("error"))[:300], data={"name": str(ev.get("name") or "")})
    return None
