"""Agent windows: named coding-agent conversations the user talks to by voice.

A window is one agent session in one directory: "window 2", the one building the snake
game, or a DeepSeek Harness conversation the user already had open in the app. The user
can send an instruction to a window, add to or correct what it is doing, stop it, and ask
how it is going; everything said to a window continues the same agent session, so the
agent keeps its context and its files.

The registry is a JSON file, so windows survive a restart of the voice session:

    {"schema": "duplexagent.agent_windows.v1", "windows": [{"n": 1, "name": "window 1", ...}]}

``find`` resolves what the user called a window (a number, its name, words from its
title, or the agent's name) and returns None rather than a guess when nothing matches.
``discover`` lists sessions the agents' own stores hold, for ``attach``.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = "duplexagent.agent_windows.v1"
MAX_TURNS = 20


def default_windows_path() -> Path:
    """One registry per user, so a window attached from the terminal is the one the voice
    session talks to: ``DUPLEXAGENT_AGENT_WINDOWS`` or ``~/.duplexagent/agent_windows.json``."""
    return Path(os.environ.get("DUPLEXAGENT_AGENT_WINDOWS", "").strip() or "~/.duplexagent/agent_windows.json").expanduser()

_ZH_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_NUMBER = re.compile(r"(?:window|win|窗口|第|号|#|no\.?)\s*([0-9]+|[一二两三四五六七八九十])|([0-9]+|[一二两三四五六七八九十])\s*(?:号|个)?\s*(?:窗口|window)", re.I)
_EN_DIGITS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
# Matches explicit numbered window references (e.g. "window 2", "window two", or their
# Chinese equivalents), excluding plural counts such as "two windows".
_SPOKEN_NUMBER = re.compile(
    r"\bwindow\s*(?:number\s*|no\.?\s*|#\s*)?([0-9]+|one|two|three|four|five|six|seven|eight|nine|ten)\b"
    r"|窗口\s*([0-9]+|[一二两三四五六七八九十])(?![0-9直下样起些点共])"
    r"|(?<![0-9])([0-9]+|[一二两三四五六七八九十])\s*号\s*窗口"
    r"|第\s*([0-9]+|[一二两三四五六七八九十])\s*个?\s*窗口",
    re.I,
)
_WORD = re.compile(r"[a-z0-9][a-z0-9_.+-]{2,}", re.I)
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_GENERIC = {"window", "windows", "the", "that", "this", "one", "agent", "conversation", "chat", "session", "窗口", "那个", "这个", "对话", "会话"}


@dataclass
class AgentWindow:
    n: int
    name: str
    agent: str
    workspace: str
    session: str = ""
    title: str = ""
    origin: str = "duplexagent"  # or dsh-app / cursor-cli for an attached session
    created: float = 0.0
    updated: float = 0.0
    task_id: str = ""  # the task this window last worked for
    state: str = "idle"  # idle | running | failed | stopped
    turns: list[dict[str, Any]] = field(default_factory=list)
    label: str = ""  # short topic label, e.g. "snake game" or "the Tetris game"

    @property
    def display(self) -> str:
        """Format ``window 2 (2048 game)``: the addressable number paired with its topic."""
        return f"{self.name} ({self.label})" if self.label else self.name

    def view(self, now: float | None = None) -> dict[str, Any]:
        """What the voice model is told about a window."""
        now = time.time() if now is None else now
        last = self.turns[-1] if self.turns else {}
        doing = str(last.get("prompt") or "")
        return {
            "window": self.name,
            "n": self.n,
            "topic": self.label or label_of(self.title),  # not "label": the guard keeps that key for benchmark truth
            "agent": self.agent,
            "state": self.state,
            "doing" if self.state == "running" else "last_request": doing[:120],
            **({"last_result": str(last.get("spoken") or last.get("error") or "")[:120]} if self.state != "running" else {}),
            "idle_min": round((now - self.updated) / 60, 1) if self.updated else None,
        }


class WindowRegistry:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else None
        self.windows: list[AgentWindow] = []
        self._by_task: dict[str, int] = {}
        self.load()

    # -- persistence ------------------------------------------------------------------
    def load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        known = set(AgentWindow.__dataclass_fields__)
        self.windows = [AgentWindow(**{k: v for k, v in w.items() if k in known}) for w in data.get("windows", []) if isinstance(w, dict)]
        for w in self.windows:
            if w.state == "running":  # a run does not survive the process that started it
                w.state = "idle"
            for t in w.turns:
                if t.get("task_id"):
                    self._by_task[str(t["task_id"])] = w.n

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"schema": SCHEMA, "windows": [asdict(w) for w in self.windows]}, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # -- lookup -----------------------------------------------------------------------
    def get(self, n: int) -> AgentWindow | None:
        return next((w for w in self.windows if w.n == n), None)

    def for_task(self, task_id: str) -> AgentWindow | None:
        n = self._by_task.get(task_id)
        return self.get(n) if n is not None else None

    def latest(self, agent: str = "") -> AgentWindow | None:
        pool = [w for w in self.windows if not agent or w.agent == agent]
        return max(pool, key=lambda w: w.updated, default=None)

    def list(self) -> list[dict[str, Any]]:
        now = time.time()
        return [w.view(now) for w in sorted(self.windows, key=lambda w: -w.updated)]

    def by_number(self, text: str) -> AgentWindow | None:
        """Return the window explicitly named by number (e.g. "stop window 2", "window two"),
        or None. Unlike ``find``, a bare number or ordinal is not enough—it must be paired with
        the word "window" (in English or Chinese)."""
        m = _SPOKEN_NUMBER.search(text or "")
        if not m:
            return None
        raw = next((g for g in m.groups() if g), "").lower()
        n = int(raw) if raw.isdigit() else _ZH_DIGITS.get(raw, _EN_DIGITS.get(raw, 0))
        return self.get(n)

    def find(self, query: str, agent: str = "") -> AgentWindow | None:
        """The window the user means, or None. A number names a window outright; otherwise
        the name, then words of the title, then the agent's name pick one, newest first."""
        q = " ".join(str(query or "").split())
        if not q or not self.windows:
            return None
        low = q.lower()
        for w in self.windows:
            if w.name.lower() == low or w.session == q:
                return w
        m = _NUMBER.search(q) or (re.fullmatch(r"\s*([0-9]+)\s*", q) and re.match(r"\s*([0-9]+)", q))
        if m:
            raw = next((g for g in m.groups() if g), "")
            n = int(raw) if raw.isdigit() else _ZH_DIGITS.get(raw, 0)
            hit = self.get(n)
            if hit is not None:
                return hit
        words = _pieces(q) - _GENERIC
        best, best_key = None, (0, 0.0)
        for w in self.windows:
            if agent and w.agent != agent:
                continue
            about = _pieces(f"{w.name} {w.label} {w.title} " + " ".join(str(t.get("prompt") or "") for t in w.turns[-3:]))
            hits = len(words & about)
            if hits and (hits, w.updated) > best_key:
                best, best_key = w, (hits, w.updated)
        if best is not None:
            return best
        for name in (agent, *[a for a in _AGENT_WORDS if a in low]):
            if name:
                hit = self.latest(_AGENT_WORDS.get(name, name))
                if hit is not None:
                    return hit
        return None

    # -- changes ----------------------------------------------------------------------
    def open(self, *, agent: str, workspace: str | Path, name: str = "", title: str = "", session: str = "", origin: str = "duplexagent") -> AgentWindow:
        n = max((w.n for w in self.windows), default=0) + 1
        now = time.time()
        w = AgentWindow(n=n, name=name.strip() or f"window {n}", agent=agent, workspace=str(workspace), session=session, title=title[:200], origin=origin, created=now, updated=now)
        self.windows.append(w)
        self.save()
        return w

    def attach(self, *, agent: str, session: str, workspace: str | Path, name: str = "", title: str = "", origin: str = "") -> AgentWindow:
        for w in self.windows:
            if w.agent == agent and w.session == session:
                if name:
                    w.name = name
                self.save()
                return w
        return self.open(agent=agent, workspace=workspace, name=name, title=title, session=session, origin=origin or f"{agent}-attached")

    def rename(self, w: AgentWindow, name: str) -> None:
        w.name = name.strip() or w.name
        self.save()

    def close(self, w: AgentWindow) -> None:
        self.windows = [x for x in self.windows if x.n != w.n]
        self._by_task = {t: n for t, n in self._by_task.items() if n != w.n}
        self.save()

    def bind(self, task_id: str, w: AgentWindow) -> None:
        self._by_task[task_id] = w.n
        w.task_id = task_id

    def started(self, w: AgentWindow, *, task_id: str, version: int, prompt: str, request: str = "") -> None:
        """``prompt`` is what the agent is sent; ``request`` the user's own words for it."""
        self.bind(task_id, w)
        w.state = "running"
        w.updated = time.time()
        if not w.title:
            w.title = " ".join((request or prompt).split())[:200]
        if not w.label:
            w.label = label_of(request or prompt)
        w.turns.append({"task_id": task_id, "version": version, "prompt": " ".join((request or prompt).split())[:300], "t": round(w.updated, 1)})
        w.turns = w.turns[-MAX_TURNS:]
        self.save()

    def finished(self, w: AgentWindow, *, ok: bool, session: str = "", spoken: str = "", error: str = "", files: list[str] | None = None) -> None:
        if session:
            w.session = session
        stopped = not ok and error in ("cancelled", "stopped")
        w.state = "idle" if ok else ("stopped" if stopped else "failed")
        w.updated = time.time()
        if w.turns:
            w.turns[-1].update({"ok": ok, "spoken": spoken[:300], **({"error": error[:200]} if error else {}), **({"files": files[:10]} if files else {})})
        self.save()


_VERB = re.compile(
    r"(?:做|写|开发|搞|生成|实现|弄|推导|分析|总结|整理|修复|修改|调试|查|看)(?:一下|一个|一款|一份|个|下)?\s*"
    r"|\b(?:build|make|write|create|fix|debug|add|implement)\s+(?:me\s+)?(?:a\s+|an\s+|the\s+)?",
    re.I,
)
_CLAUSE = re.compile(r"[，,。.！!？?；;\n]")


def label_of(text: str) -> str:
    """Derive a short topic label from the opening request (e.g. "Can you open a new window?
    Build a 2048 game." -> "2048 game"). Uses the object of the first concrete work verb,
    falling back to the first clause."""
    t = " ".join(str(text or "").split())
    for m in _VERB.finditer(t):
        obj = _short(_CLAUSE.split(t[m.end():], maxsplit=1)[0])
        # Skip vague lead-in objects like "some code" so the concrete second clause wins.
        if len(obj) >= 2 and _bare(obj) not in _VAGUE_OBJECTS:
            return obj[:12] if _CJK.search(obj) else " ".join(obj.split()[:5])[:40]
    first = _short(_CLAUSE.split(t, maxsplit=1)[0]) or t
    return first[:12] if _CJK.search(first) else " ".join(first.split()[:5])[:40]


# Generic nouns that carry no distinguishing topic on their own.
_VAGUE_OBJECTS = {"代码", "程序", "东西", "项目", "工作", "任务", "事情", "事", "活", "demo", "code", "program", "app", "thing", "something", "project", "task"}
# Strip trailing question/conjunction tails so only the subject noun phrase remains.
_QUESTION_TAIL = re.compile(r"(?:应该|应当|该|要|能|可以)?(?:怎么|怎样|如何|为什么|是什么|有哪些|有什么|好不好|行不行).*$|\s+(?:and|so|then|that|which)\b.*$", re.I)


def _short(obj: str) -> str:
    obj = _QUESTION_TAIL.sub("", obj.strip()).strip()
    return re.sub(r"(?:吧|吗|呢|了|啊)+$", "", obj).strip()


def _bare(obj: str) -> str:
    """Strip leading quantifiers and size adjectives (e.g. "a small demo" -> "demo")."""
    low = re.sub(r"^(?:一|两|几)?(?:份|个|段|款|点|些)?(?:小|简单的?|新的?|small|simple|new|little|quick)?\s*", "", obj.strip().lower())
    return re.sub(r"^(?:a|an|the|some)\s+", "", low).strip()


_AGENT_WORDS = {"cursor": "cursor", "codex": "codex", "claude": "claude", "dsh": "dsh", "deepseek": "dsh", "qwen": "qwen", "gemini": "gemini", "opencode": "opencode"}


def _pieces(text: str) -> set[str]:
    """Extract English words and Chinese character bigrams for fuzzy topic matching."""
    low = (text or "").lower()
    out = {w for w in _WORD.findall(low)}
    for run in _CJK.findall(low):
        out |= {run[i : i + 2] for i in range(len(run) - 1)}
    return out


# --------------------------------------------------------------------------- #
# sessions the agents already hold
# --------------------------------------------------------------------------- #
def discover(limit: int = 30) -> list[dict[str, Any]]:
    """Existing agent sessions on this machine, newest first: DeepSeek Harness sessions
    (``~/.dsh/sessions/<encoded dir>/session-*``) and Cursor CLI chats (``~/.cursor/chats``)."""
    found: list[dict[str, Any]] = []
    dsh_root = Path(os.environ.get("DSH_HOME", "~/.dsh")).expanduser() / "sessions"
    if dsh_root.is_dir():
        for d in dsh_root.iterdir():
            if not d.is_dir():
                continue
            workspace = _decode_dsh_dir(d.name)
            for s in d.glob("session-*"):
                found.append({"agent": "dsh", "session": s.name, "workspace": workspace or "", "updated": _mtime(s), "title": "", "origin": "dsh-app"})
    chats = Path("~/.cursor/chats").expanduser()
    if chats.is_dir():
        for meta in chats.glob("*/*/meta.json"):
            info: dict[str, Any] = {}
            try:
                info = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
            title = str(info.get("name") or info.get("title") or "")
            found.append({"agent": "cursor", "session": meta.parent.name, "workspace": str(info.get("workspace") or info.get("cwd") or ""), "updated": _mtime(meta.parent), "title": title[:80], "origin": "cursor-cli"})
    found.sort(key=lambda x: -x["updated"])
    return found[:limit]


def _mtime(p: Path) -> float:
    try:
        return max([p.stat().st_mtime] + [c.stat().st_mtime for c in p.iterdir()])
    except OSError:
        return 0.0


def _decode_dsh_dir(name: str) -> str | None:
    """``--Users-me-my-project--`` -> ``/Users/me/my-project``. The encoding turns every
    ``/`` into ``-``, so the path is rebuilt by walking directories that exist."""
    parts = [p for p in name.strip("-").split("-")]
    if not parts or not parts[0]:
        return None

    def walk(base: Path, i: int) -> Path | None:
        if i == len(parts):
            return base
        for j in range(len(parts), i, -1):
            nxt = base / "-".join(parts[i:j])
            if nxt.is_dir():
                got = walk(nxt, j)
                if got is not None:
                    return got
        return None

    got = walk(Path("/"), 0)
    return str(got) if got is not None else None
