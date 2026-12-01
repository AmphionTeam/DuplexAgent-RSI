"""Coding agents that ship as a command-line program.

Each one has a headless mode: give it a prompt, it works in the current directory and
prints its steps as JSON lines. A ``CliProfile`` is the data that differs between them
(the argv, how to resume a session, how to grant file access); ``CliAgent`` runs any
profile and ``normalise`` turns each program's event shapes into ``AgentEvent``.

Access is always explicit. A headless agent cannot stop and ask the user, so the
deployment chooses up front what it may do:

    read-only   read and answer; no writes
    workspace   write files and run commands for the task (default). Confined by the
                program's own sandbox where it has one (codex); otherwise the confinement
                is only that each task runs in its own directory.
    full        no sandbox and no approval at all

Profiles are data, and a program's flags change between releases. ``source`` on each
profile says where its invocation comes from. Override any of it with
``DUPLEXAGENT_AGENT_CMD`` (a whole command line) or ``DUPLEXAGENT_AGENT_ARGS``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable

from duplexagent.backends.agents.base import AgentEvent, AgentResult, AgentTask

ACCESS_MODES = ("read-only", "workspace", "full")
_PLACEHOLDER = re.compile(r"\{(prompt|workspace|session|model|system)\}")
# the DSH bridge token lets its holder drive DeepSeek Harness; a coding agent has no use for it
_PRIVATE_ENV = ("DUPLEX_DSH_TOKEN",)


@dataclass(frozen=True)
class CliProfile:
    name: str
    bins: tuple[str, ...]
    # argv after the binary. Scalars: {prompt} {workspace} {session} {model} {system}.
    # Whole-token expansions: {access} {model_args} {system_args} {extra}.
    argv: tuple[str, ...]
    resume_argv: tuple[str, ...] = ()  # used when the task has a session to continue; () = cannot resume
    model_args: tuple[str, ...] = ()
    system_args: tuple[str, ...] = ()  # () = the brief is put in front of the prompt
    access: dict[str, tuple[str, ...]] = field(default_factory=dict)
    source: str = ""
    install: str = ""
    paths: tuple[str, ...] = ()  # install locations tried when the binary is not on PATH
    notes: str = ""


PROFILES: dict[str, CliProfile] = {
    p.name: p
    for p in (
        CliProfile(
            name="codex",
            bins=("codex",),
            argv=("exec", "--json", "--skip-git-repo-check", "{access}", "{model_args}", "{extra}", "{prompt}"),
            resume_argv=("exec", "--json", "--skip-git-repo-check", "{access}", "{model_args}", "{extra}", "resume", "{session}", "{prompt}"),
            model_args=("-m", "{model}"),
            access={"read-only": ("--sandbox", "read-only"), "workspace": ("--sandbox", "workspace-write"), "full": ("--sandbox", "danger-full-access")},
            source="developers.openai.com/codex/noninteractive (read 2026-11); flag order for `resume` not exercised",
            install="npm i -g @openai/codex",
        ),
        CliProfile(
            name="claude",
            bins=("claude",),
            argv=("-p", "{prompt}", "--output-format", "stream-json", "--verbose", "{access}", "{model_args}", "{system_args}", "{extra}"),
            resume_argv=("-p", "{prompt}", "--output-format", "stream-json", "--verbose", "--resume", "{session}", "{access}", "{model_args}", "{system_args}", "{extra}"),
            model_args=("--model", "{model}"),
            system_args=("--append-system-prompt", "{system}"),
            access={
                "read-only": ("--permission-mode", "plan"),
                "workspace": ("--permission-mode", "acceptEdits", "--allowedTools", "Bash,Read,Edit,Write,Glob,Grep"),
                "full": ("--dangerously-skip-permissions",),
            },
            source="code.claude.com/docs/en/headless (read 2026-11); not exercised",
            install="npm i -g @anthropic-ai/claude-code",
        ),
        CliProfile(
            name="qwen",
            bins=("qwen",),
            argv=("-p", "{prompt}", "--output-format", "stream-json", "{access}", "{model_args}", "{extra}"),
            model_args=("-m", "{model}"),
            access={"read-only": ("--approval-mode", "plan"), "workspace": ("--approval-mode", "auto-edit"), "full": ("--yolo",)},
            source="`-p --yolo --output-format stream-json` is what this project's earlier demo ran; the other access flags are not exercised",
            install="npm i -g @qwen-code/qwen-code",
        ),
        CliProfile(
            name="gemini",
            bins=("gemini",),
            argv=("-p", "{prompt}", "--output-format", "stream-json", "{access}", "{model_args}", "{extra}"),
            model_args=("-m", "{model}"),
            access={"read-only": ("--approval-mode", "default"), "workspace": ("--approval-mode", "auto_edit"), "full": ("--yolo",)},
            source="from memory of the gemini-cli headless flags; not exercised",
            install="npm i -g @google/gemini-cli",
        ),
        CliProfile(
            name="opencode",
            bins=("opencode",),
            argv=("run", "--format", "json", "{model_args}", "{extra}", "{prompt}"),
            resume_argv=("run", "--format", "json", "--session", "{session}", "{model_args}", "{extra}", "{prompt}"),
            model_args=("--model", "{model}"),
            access={},  # opencode takes its permissions from opencode.json, not from flags
            source="`opencode run` is documented (opencode.ai/docs/cli, read 2026-11); `--format json` and `--session` are from memory; not exercised",
            install="npm i -g opencode-ai",
        ),
        CliProfile(
            name="cursor",
            bins=("cursor-agent", "agent"),
            paths=("~/.local/bin/cursor-agent",),
            argv=("-p", "--output-format", "stream-json", "--trust", "--workspace", "{workspace}", "{access}", "{model_args}", "{extra}", "{prompt}"),
            resume_argv=("-p", "--output-format", "stream-json", "--trust", "--workspace", "{workspace}", "--resume", "{session}", "{access}", "{model_args}", "{extra}", "{prompt}"),
            model_args=("--model", "{model}"),
            # without --force a headless run may edit files but not run commands
            access={"read-only": ("--mode", "ask"), "workspace": ("--force",), "full": ("--force", "--sandbox", "disabled")},
            source="cursor-agent --help and recorded stream-json runs (2026-11); `--resume <chatId>` exercised; `--mode ask` not exercised",
            install="curl https://cursor.com/install -fsS | bash",
            notes="model ids: `cursor-agent models` (e.g. grok-4.7-medium-fast); empty = the account's Auto",
        ),
        CliProfile(
            name="dsh",
            bins=("dsh",),
            paths=("/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh", "~/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"),
            argv=("--profile", "headless", "--json", "{extra}", "{prompt}"),
            resume_argv=("--profile", "headless", "--json", "--session-id", "{session}", "{extra}", "{prompt}"),
            # the headless profile has no permission or model flags: it runs with the tools and
            # model its profile configures, in the working directory
            access={},
            source="`dsh --profile headless --help` and recorded --json runs (2026-11); `--session-id` resume exercised",
            install="install the DeepSeek Harness app; needs DEEPSEEK_API_KEY",
            notes="sessions are stored per working directory (~/.dsh/sessions); a session made in the app is resumed by running in its directory",
        ),
    )
}

AUTO_ORDER = ("codex", "claude", "dsh", "cursor", "qwen", "gemini", "opencode")


def custom_profile(command: str) -> tuple[CliProfile, str]:
    """``DUPLEXAGENT_AGENT_CMD='mytool --json {prompt}'`` -> (profile, binary). ``{prompt}`` is
    appended when the command does not place it."""
    parts = shlex.split(command)
    if not parts:
        raise ValueError("DUPLEXAGENT_AGENT_CMD is empty")
    argv = tuple(parts[1:])
    if not any("{prompt}" in a for a in argv):
        argv += ("{prompt}",)
    return CliProfile(name="custom", bins=(parts[0],), argv=argv, source="DUPLEXAGENT_AGENT_CMD"), parts[0]


def find_binary(profile: CliProfile) -> str:
    for b in profile.bins:
        path = shutil.which(b)
        if path:
            return path
    for p in profile.paths:
        full = os.path.expanduser(p)
        if os.path.isfile(full) and os.access(full, os.X_OK):
            return full
    return ""


def installed() -> dict[str, str]:
    """Profile name -> binary path, for every known agent CLI found on PATH.

    A program that is merely called ``agent`` is not taken for Cursor's here: auto-detection
    must not hand a prompt to an unrelated binary. Name it with ``DUPLEXAGENT_AGENT=cursor``."""
    out: dict[str, str] = {}
    for name in AUTO_ORDER:
        path = find_binary(PROFILES[name])
        if path and os.path.basename(path) != "agent":
            out[name] = path
    return out


# --------------------------------------------------------------------------- #
# event normalisation
# --------------------------------------------------------------------------- #
def describe_tool(name: str, args: Any) -> str:
    """A tool call as a short phrase a voice assistant could say."""
    a = args if isinstance(args, dict) else {}
    low = (name or "").lower()
    path = str(a.get("file_path") or a.get("path") or a.get("filePath") or a.get("absolute_path") or a.get("notebook_path") or "")
    leaf = os.path.basename(path.rstrip("/")) if path else ""
    cmd = a.get("command") or a.get("cmd") or ""
    if isinstance(cmd, list):
        cmd = " ".join(str(c) for c in cmd)
    cmd = " ".join(str(cmd).split())
    if cmd or low in ("bash", "shell", "run_shell_command", "command_execution", "exec", "terminal"):
        short = cmd if len(cmd) <= 70 else cmd[:67] + "..."
        return f"running {short}" if short else "running a command"
    if any(k in low for k in ("write", "create")):
        return f"writing {leaf}" if leaf else "writing a file"
    if any(k in low for k in ("edit", "replace", "patch", "file_change", "update")):
        return f"editing {leaf}" if leaf else "editing files"
    if any(k in low for k in ("read", "view", "cat")):
        return f"reading {leaf}" if leaf else "reading files"
    if any(k in low for k in ("grep", "glob", "search_file", "find", "ls", "list")):
        what = str(a.get("pattern") or a.get("query") or leaf)[:50]
        return f"searching the project for {what}" if what else "searching the project"
    if "search" in low or "fetch" in low or "web" in low:
        what = str(a.get("query") or a.get("url") or a.get("prompt") or "")[:60]
        return f"looking up {what}" if what else "looking something up"
    if "todo" in low or "plan" in low:
        return "updating its plan"
    return f"using {name}" if name else "working"


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") in ("text", "output_text", None))
    if isinstance(content, dict):
        return str(content.get("text") or "")
    return ""


def normalise(obj: dict[str, Any]) -> list[AgentEvent]:
    """One JSON line from any supported CLI -> zero or more ``AgentEvent``.

    Unknown shapes produce nothing: they are still counted and the raw line still
    reaches the run log, so a new event type degrades to less progress, not a crash."""
    t = str(obj.get("type") or "")
    sub = str(obj.get("subtype") or "")
    out: list[AgentEvent] = []
    sid = obj.get("session_id") or obj.get("sessionID") or obj.get("thread_id") or obj.get("chat_id")

    # codex ----------------------------------------------------------------
    if t == "thread.started":
        return [AgentEvent("session", str(obj.get("thread_id") or ""))]
    if t in ("item.started", "item.completed", "item.updated"):
        item = obj.get("item") or {}
        it = str(item.get("type") or "")
        if it == "agent_message":
            return [AgentEvent("message", str(item.get("text") or ""))] if t == "item.completed" else []
        if it == "command_execution":
            if t != "item.started":
                return []
            return [AgentEvent("tool", describe_tool("command_execution", {"command": item.get("command")}), {"name": "command", "command": str(item.get("command") or "")[:300]})]
        if it == "file_change":
            if t != "item.completed":
                return []
            paths = [str(c.get("path") or "") for c in (item.get("changes") or []) if isinstance(c, dict)]
            names = ", ".join(os.path.basename(p) for p in paths[:3] if p)
            return [AgentEvent("tool", f"editing {names}" if names else "editing files", {"name": "file_change", "path": paths[0] if paths else ""})]
        if it in ("mcp_tool_call", "web_search"):
            if t != "item.started":
                return []
            name = str(item.get("tool") or it)
            return [AgentEvent("tool", describe_tool(name if it == "mcp_tool_call" else "web_search", {"query": item.get("query")}), {"name": name})]
        if it == "error":
            return [AgentEvent("error", str(item.get("message") or ""))]
        return []
    if t == "turn.completed":
        return [AgentEvent("usage", "", {"usage": obj.get("usage") or {}})]
    if t == "turn.failed":
        return [AgentEvent("error", str((obj.get("error") or {}).get("message") or "turn failed"))]

    # dsh (DeepSeek Harness headless --json) --------------------------------
    if t == "session" and obj.get("sessionId"):
        return [AgentEvent("session", str(obj["sessionId"]))]
    if t == "tool_call" and "tool" in obj and not isinstance(obj.get("tool_call"), dict):
        name = str(obj.get("tool") or "tool")
        args = obj.get("input") if isinstance(obj.get("input"), dict) else {}
        return [AgentEvent("tool", describe_tool(name, args), {"name": name, "input": args, "path": str(args.get("file_path") or args.get("path") or ""), "command": str(args.get("command") or "")[:300]})]
    if t == "tool_result" and "callId" in obj:
        status = str(obj.get("status") or "")
        return [AgentEvent("error", str(obj.get("result") or "tool failed")[:300], {"status": "tool_failed"})] if status in ("failed", "error") else []
    if t == "text" and "part" not in obj:
        text = str(obj.get("text") or "")
        return [AgentEvent("message", text)] if text else []
    if t == "final":
        return [AgentEvent("result", str(obj.get("text") or ""))]
    if t == "status":
        if obj.get("phase") == "turn_end":
            kind = str((obj.get("reason") or {}).get("kind") or "")
            if kind and kind != "completed":
                return [AgentEvent("error", f"turn ended: {kind}", {"status": kind})]
        if obj.get("phase") == "step_end" and isinstance(obj.get("usage"), dict):
            return [AgentEvent("usage", "", {"usage": obj["usage"]})]
        return []

    # claude / qwen / cursor -----------------------------------------------
    if t == "system":
        if sub == "init" and sid:
            out.append(AgentEvent("session", str(sid)))
        return out
    if t == "assistant" and isinstance(obj.get("message"), dict):
        if sid:
            out.append(AgentEvent("session", str(sid)))
        for block in obj["message"].get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text"):
                out.append(AgentEvent("message", str(block["text"]), {"partial": "timestamp_ms" in obj and "model_call_id" not in obj}))
            elif block.get("type") == "tool_use":
                name = str(block.get("name") or "tool")
                args = block.get("input") or {}
                out.append(AgentEvent("tool", describe_tool(name, args), {"name": name, "input": args, "path": str((args or {}).get("file_path") or (args or {}).get("path") or ""), "command": str((args or {}).get("command") or "")[:300]}))
        return out
    if t == "tool_call":  # cursor: {"tool_call": {"writeToolCall": {"args": {...}}}}
        if sub != "started":
            return []
        call = obj.get("tool_call") or {}
        for key, val in call.items():
            if isinstance(val, dict):
                name = key.removesuffix("ToolCall")
                args = val.get("args") or {}
                return [AgentEvent("tool", describe_tool(name, args), {"name": name, "input": args, "path": str(args.get("path") or ""), "command": str(args.get("command") or "")[:300]})]
        return []
    if t == "result":
        if sid:
            out.append(AgentEvent("session", str(sid)))
        text = obj.get("result")
        failed = bool(obj.get("is_error")) or sub.startswith("error") or str(obj.get("status") or "") in ("error", "failed")
        if failed:
            out.append(AgentEvent("error", str(text or obj.get("error") or sub or "agent reported an error")))
        else:
            out.append(AgentEvent("result", text if isinstance(text, str) else ""))
        return out

    # gemini ----------------------------------------------------------------
    if t == "init":
        return [AgentEvent("session", str(sid))] if sid else []
    if t == "message":
        if str(obj.get("role") or "assistant") != "assistant":
            return []
        text = _text_of(obj.get("content"))
        return [AgentEvent("message", text, {"partial": bool(obj.get("delta"))})] if text else []
    if t == "tool_use":
        part = obj.get("part") if isinstance(obj.get("part"), dict) else None
        if part is not None:  # opencode
            name = str(part.get("tool") or "tool")
            args = (part.get("state") or {}).get("input") or {}
            ev = AgentEvent("tool", describe_tool(name, args), {"name": name, "input": args})
            return ([AgentEvent("session", str(sid))] if sid else []) + [ev]
        name = str(obj.get("tool_name") or obj.get("name") or "tool")
        args = obj.get("parameters") or obj.get("input") or {}
        return [AgentEvent("tool", describe_tool(name, args), {"name": name, "input": args})]

    # opencode --------------------------------------------------------------
    if t == "text" and isinstance(obj.get("part"), dict):
        text = str(obj["part"].get("text") or "")
        return ([AgentEvent("session", str(sid))] if sid else []) + ([AgentEvent("message", text)] if text else [])
    if t == "error":
        err = obj.get("error")
        msg = (err.get("message") or (err.get("data") or {}).get("message") or err.get("name")) if isinstance(err, dict) else (err or obj.get("message"))
        return [AgentEvent("error", str(msg or "agent error"))]
    return out


# --------------------------------------------------------------------------- #
# runner
# --------------------------------------------------------------------------- #
def _snapshot(root: Path, cap: int = 4000) -> dict[str, float] | None:
    """Relative path -> mtime for the workspace; None when it is too large to diff cheaply."""
    seen: dict[str, float] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in ("node_modules", "__pycache__", "venv", "target", "dist", "build")]
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            try:
                seen[os.path.relpath(full, root)] = os.path.getmtime(full)
            except OSError:
                continue
            if len(seen) > cap:
                return None
    return seen


class CliAgent:
    def __init__(
        self,
        profile: CliProfile,
        *,
        binary: str = "",
        model: str = "",
        access: str = "workspace",
        extra_args: tuple[str, ...] | list[str] = (),
        env: dict[str, str] | None = None,
        log_dir: str | Path | None = None,
    ) -> None:
        if access not in ACCESS_MODES:
            raise ValueError(f"agent access must be one of {ACCESS_MODES}, got {access!r}")
        self.profile = profile
        self.name = profile.name
        self.binary = binary or find_binary(profile)
        self.model = model
        self.access = access
        self.extra_args = tuple(extra_args)
        self.env = dict(env or {})
        self.log_dir = Path(log_dir) if log_dir else None
        self._procs: dict[str, asyncio.subprocess.Process] = {}

    @property
    def available(self) -> bool:
        return bool(self.binary) and (os.path.isabs(self.binary) and os.access(self.binary, os.X_OK) or bool(shutil.which(self.binary)))

    def describe(self) -> dict[str, Any]:
        return {"agent": self.name, "binary": self.binary or "(not found)", "model": self.model or "(agent default)", "access": self.access, "resume": bool(self.profile.resume_argv), "profile_source": self.profile.source}

    def build_argv(self, task: AgentTask, *, resume: bool) -> list[str]:
        p = self.profile
        model = task.model or self.model
        system_inline = bool(p.system_args) and bool(task.system)
        prompt = task.prompt if system_inline or not task.system else f"{task.system}\n\n---\n\n{task.prompt}"
        scalars = {"prompt": prompt, "workspace": str(task.workspace or "."), "session": task.resume, "model": model, "system": task.system}
        lists = {
            "{access}": p.access.get(self.access, ()),
            "{model_args}": p.model_args if model else (),
            "{system_args}": p.system_args if system_inline else (),
            "{extra}": self.extra_args,
        }

        def fill(token: str) -> str:
            # one pass: a prompt that contains "{model}" or "{workspace}" stays as written
            return _PLACEHOLDER.sub(lambda m: scalars.get(m.group(1), m.group(0)), token)

        argv = [self.binary]
        for token in p.resume_argv if resume else p.argv:
            if token in lists:
                argv.extend(fill(x) for x in lists[token])
            else:
                argv.append(fill(token))
        return argv

    async def steer(self, task_id: str, text: str) -> bool:
        # A headless run reads its prompt once. A correction is delivered by stopping the run
        # and continuing the same session and workspace with the new instruction.
        return False

    async def run(self, task: AgentTask, on_event: Callable[[AgentEvent], Awaitable[None]] | None = None) -> AgentResult:
        if not self.available:
            hint = f" (install: {self.profile.install})" if self.profile.install else ""
            return AgentResult(ok=False, error=f"agent_not_installed:{self.name}{hint}")
        # absolute: the agent runs with cwd=workspace, so a relative {workspace} argument would resolve twice
        workspace = Path(task.workspace or ".").resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        task = replace(task, workspace=workspace)
        before = _snapshot(workspace)
        t0 = time.monotonic()
        resume = bool(task.resume and self.profile.resume_argv)
        result = await self._run_once(task, workspace, resume, on_event)
        if resume and not result.ok and result.events == 0 and result.error != "agent_timeout":
            # the resume invocation itself was refused (session gone, flag changed): the files
            # are still in the workspace, so a fresh session can carry on from them
            if on_event is not None:
                await on_event(AgentEvent("error", f"resume failed ({result.error[:120]}); starting a fresh session in the same workspace", {"status": "resume_fallback"}))
            result = await self._run_once(replace(task, resume=""), workspace, False, on_event)
        after = _snapshot(workspace)
        if before is not None and after is not None:
            result.files = sorted(p for p, m in after.items() if before.get(p) != m)[:200]
        result.seconds = round(time.monotonic() - t0, 2)
        return result

    async def _run_once(self, task: AgentTask, workspace: Path, resume: bool, on_event: Callable[[AgentEvent], Awaitable[None]] | None) -> AgentResult:
        argv = self.build_argv(task, resume=resume)
        env = {k: v for k, v in {**os.environ, **self.env}.items() if k not in _PRIVATE_ENV}
        log = None
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log = open(self.log_dir / f"{task.task_id}.v{task.version}.jsonl", "a", encoding="utf-8")  # noqa: SIM115 - closed in finally
            # the prompt is in the trace already; the log records the shape of the call, not its text
            log.write(json.dumps({"argv": [a if len(a) < 200 else a[:80] + f"...({len(a)} chars)" for a in argv], "cwd": str(workspace), "resume": resume}, ensure_ascii=False) + "\n")
        state = {"events": 0, "session": task.resume if resume else "", "final": "", "last": "", "buffer": "", "error": ""}
        tools: list[dict[str, Any]] = []
        plain: list[str] = []
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(workspace),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,  # own process group: a cancel takes the agent's children with it
                limit=16 * 1024 * 1024,
            )
        except OSError as exc:
            if log:
                log.close()
            return AgentResult(ok=False, error=f"agent_spawn_failed:{type(exc).__name__}:{str(exc)[:160]}")
        self._procs[task.task_id] = proc

        async def pump() -> None:
            assert proc.stdout is not None
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:  # one line over the buffer limit: skip it, keep the run
                    continue
                if not line:
                    return
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                if log:
                    log.write(text + "\n")
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError:
                    plain.append(text)
                    continue
                if not isinstance(obj, dict):
                    plain.append(text)
                    continue
                for ev in normalise(obj):
                    state["events"] += 1
                    if ev.kind == "session":
                        if ev.text and ev.text != state["session"]:
                            state["session"] = ev.text
                        else:
                            continue
                    elif ev.kind == "message":
                        if ev.data.get("partial"):
                            state["buffer"] += ev.text
                        else:
                            state["last"] = ev.text
                            state["buffer"] = ""
                    elif ev.kind == "tool":
                        tools.append({"name": ev.data.get("name"), "summary": ev.text})
                        if state["buffer"].strip():
                            state["last"] = state["buffer"]
                        state["buffer"] = ""
                    elif ev.kind == "result":
                        state["final"] = ev.text or state["final"]
                    elif ev.kind == "error":
                        state["error"] = ev.text[:400]
                    if on_event is not None:
                        await on_event(ev)

        async def drain_err() -> str:
            assert proc.stderr is not None
            data = await proc.stderr.read()
            return data.decode("utf-8", "replace")

        err_task = asyncio.ensure_future(drain_err())
        timed_out = False
        try:
            await asyncio.wait_for(pump(), timeout=task.timeout_s)
            await asyncio.wait_for(proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            timed_out = True
            await self._kill(proc)
        except asyncio.CancelledError:
            await self._kill(proc)
            err_task.cancel()
            raise
        finally:
            self._procs.pop(task.task_id, None)
            if log:
                log.close()
        stderr = ""
        with contextlib.suppress(Exception):
            stderr = await asyncio.wait_for(err_task, timeout=2)
        final = state["final"] or state["buffer"].strip() or state["last"] or "\n".join(plain[-40:])
        rc = proc.returncode
        error = ""
        if timed_out:
            error = "agent_timeout"
        elif rc not in (0, None):
            tail = " ".join((state["error"] or stderr or "").split())[-240:]
            error = f"agent_exit_{rc}:{tail}" if tail else f"agent_exit_{rc}"
        elif state["error"] and not final.strip():
            error = f"agent_error:{state['error'][:240]}"
        elif not final.strip():
            error = "agent_empty_output"
        return AgentResult(ok=not error, text=final, error=error, session=str(state["session"]), events=int(state["events"]), tools=tools[:100], returncode=rc)

    @staticmethod
    async def _kill(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        for sig, wait_s in ((signal.SIGTERM, 3.0), (signal.SIGKILL, 2.0)):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                with contextlib.suppress(ProcessLookupError):
                    proc.send_signal(sig)
            try:
                await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=wait_s)
                return
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                raise


def agent_from_env(env: dict[str, str] | None = None, *, log_dir: str | Path | None = None) -> CliAgent | None:
    """The coding agent this deployment uses, or None.

        DUPLEXAGENT_AGENT          codex | claude | dsh | cursor | qwen | gemini | opencode | custom | auto | off
                                   (default auto: the first of those found on PATH)
        DUPLEXAGENT_AGENT_CMD      custom command line; ``{prompt}`` marks where the task goes
        DUPLEXAGENT_AGENT_BIN      path to the program when it is not on PATH
        DUPLEXAGENT_AGENT_MODEL    model id handed to the agent
        DUPLEXAGENT_AGENT_ACCESS   read-only | workspace (default) | full
        DUPLEXAGENT_AGENT_ARGS     extra arguments, shell-quoted
    """
    env = os.environ if env is None else env
    choice = (env.get("DUPLEXAGENT_AGENT", "").strip() or "auto").lower()
    if choice in ("off", "none", "0", "false"):
        return None
    common = {
        "model": env.get("DUPLEXAGENT_AGENT_MODEL", "").strip(),
        "access": env.get("DUPLEXAGENT_AGENT_ACCESS", "").strip() or "workspace",
        "extra_args": tuple(shlex.split(env.get("DUPLEXAGENT_AGENT_ARGS", ""))),
        "log_dir": log_dir,
    }
    command = env.get("DUPLEXAGENT_AGENT_CMD", "").strip()
    if choice == "custom" or (choice == "auto" and command):
        profile, binary = custom_profile(command)
        return CliAgent(profile, binary=binary, **common)
    choice = ALIASES.get(choice, choice)
    if choice == "auto":
        found = installed()
        if not found:
            return None
        name = next(iter(found))
        return CliAgent(PROFILES[name], binary=found[name], **{**common, "model": common["model"] or _model_for(env, name)})
    if choice not in PROFILES:
        raise ValueError(f"unknown DUPLEXAGENT_AGENT {choice!r}; known: {', '.join(PROFILES)}, custom, auto, off")
    return CliAgent(PROFILES[choice], binary=env.get("DUPLEXAGENT_AGENT_BIN", "").strip(), **{**common, "model": common["model"] or _model_for(env, choice)})


ALIASES = {"cursor-agent": "cursor", "deepseek": "dsh", "deepseek-harness": "dsh", "claude-code": "claude", "qwen-code": "qwen", "dsh-desktop": "dsh-app", "dsh桌面版": "dsh-app"}


def _model_for(env: Any, name: str) -> str:
    return str(env.get(f"DUPLEXAGENT_AGENT_MODEL_{name.upper()}", "") or "").strip()


def agents_from_env(env: dict[str, str] | None = None, *, log_dir: str | Path | None = None) -> dict[str, CliAgent]:
    """Every coding agent the user can name by voice: the configured one first, then each
    other known CLI that is installed. ``DUPLEXAGENT_AGENTS=dsh,cursor`` limits the set;
    ``DUPLEXAGENT_AGENT_MODEL_<NAME>`` sets one agent's model (``..._CURSOR=grok-4.7-medium-fast``).

    ``dsh-app`` (the DeepSeek Harness desktop, through its plugin) is one of them whenever the
    plugin's bridge is up; ``DUPLEXAGENT_AGENT=dsh-app`` makes it the default."""
    from duplexagent.backends.agents.dsh_app import DshAppAgent, bridge_config

    env = os.environ if env is None else env
    allowed = [ALIASES.get(a.strip().lower(), a.strip().lower()) for a in env.get("DUPLEXAGENT_AGENTS", "").split(",") if a.strip()]
    raw = (env.get("DUPLEXAGENT_AGENT", "").strip() or "auto").lower()
    choice = ALIASES.get(raw, raw)
    if choice in ("off", "none", "0", "false"):
        return {}
    app = None
    url, token = bridge_config(env)
    if url and token and (not allowed or "dsh-app" in allowed or choice == "dsh-app"):
        app = DshAppAgent(url=url, token=token, cwd=str(env.get("DUPLEX_DSH_CWD", "") or ""))
    out: dict[str, Any] = {}
    if choice == "dsh-app":
        if app is not None:
            out[app.name] = app
        env = {**env, "DUPLEXAGENT_AGENT": "auto"}
    first = agent_from_env(env, log_dir=log_dir)
    if first is not None and first.available and (not allowed or first.name in allowed):
        out.setdefault(first.name, first)
    access = env.get("DUPLEXAGENT_AGENT_ACCESS", "").strip() or "workspace"
    if first is not None or choice == "dsh-app":
        for name, path in installed().items():
            if name in out or (allowed and name not in allowed):
                continue
            out[name] = CliAgent(PROFILES[name], binary=path, model=_model_for(env, name), access=access, log_dir=log_dir)
    if app is not None:
        out.setdefault(app.name, app)
    return out
