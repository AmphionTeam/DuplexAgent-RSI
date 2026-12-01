"""Worker: turns a TaskSpec into a backend request and parses the structured
result. The transport (OpenAI-compatible API, mock, agent SDK) lives in
``duplexagent.backends``; this module owns *what the backend sees*.

Editable data surface: ``genome/worker/``
  instructions.md   backend system prompt (asks for a JSON result)
  config.json       model, generation, context packaging, tool selection rules
  decisions.json    ``skill``: which one skill card handles the task.
                    ``route``: text model (``llm``) or coding agent (``agent``).
  skills/*.md       skill cards attached when the objective matches
  agent.md          brief handed to the coding agent on the ``agent`` route
Result schema: ``genome/worker/result_schema.json``
When ``skill`` abstains, the cards' trigger words and task kinds pick. When ``route``
abstains, its declared fallback rules do; with no rule the text model is used.
"""

from __future__ import annotations

import contextvars
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from duplexagent.core.task import TaskSpec, WorkerResult
from duplexagent.harness.base import Genome, HarnessContext, WorkerModule, WorkerRequest

_JSON_BLOCK = re.compile(r"\{.*\}", re.S)


class Worker(WorkerModule):
    def __init__(self, genome: Genome) -> None:
        super().__init__(genome)
        self.cfg = genome.json("worker")
        self.instructions = genome.text("worker", "instructions.md")
        self.agent_brief = genome.text("worker", "agent.md")
        self.result_schema = genome.json("worker", "result_schema.json", {})
        self.skills = self._load_skills()

    def _load_skills(self) -> list[dict[str, Any]]:
        out = []
        skills_dir = self.genome.path("worker", "skills")
        if not skills_dir.exists():
            return out
        for p in sorted(skills_dir.glob("*.md")):
            text = p.read_text(encoding="utf-8")
            head, _, body = text.partition("\n---\n")
            meta: dict[str, Any] = {}
            for line in head.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
            triggers = [t.strip().lower() for t in meta.get("triggers", "").split(",") if t.strip()]
            out.append({"name": meta.get("name", p.stem), "triggers": triggers, "kinds": meta.get("kinds", "").split(","), "body": body.strip(), "tool": _maybe_json(meta.get("tool"))})
        return out

    # ------------------------------------------------------------------ #
    def build_request(self, ctx: HarnessContext, spec: TaskSpec) -> WorkerRequest:
        pack = self.cfg.get("context", {})
        n_turns = int(pack.get("recent_turns", 6))
        include_asr = bool(pack.get("include_settled_asr", True))
        include_prior = bool(pack.get("include_prior_results", True))

        fast = self._route_fast(ctx, spec)
        skills_f = None
        if fast is None and getattr(ctx.decisions, "blocking", False):
            # worker.route and worker.skill each cost a decider round trip; ask both at once
            pool = ThreadPoolExecutor(max_workers=1)
            skills_f = pool.submit(contextvars.copy_context().run, self._select_skills, ctx, spec)
            pool.shutdown(wait=False)
        route, hint = fast or self._route(ctx, spec)
        if route == "agent":
            return self._agent_request(ctx, spec, hint)
        skills = skills_f.result() if skills_f is not None else self._select_skills(ctx, spec)
        system = self.instructions.strip()
        if skills:
            system += "\n\n## Skills\n" + "\n\n".join(f"### {s['name']}\n{s['body']}" for s in skills)
        if self.result_schema:
            system += "\n\n## Output\nReturn ONLY a JSON object matching this schema:\n" + json.dumps(self.result_schema, ensure_ascii=False)

        user_parts = [f"Task: {spec.objective}"]
        if spec.relation.kind == "refine":
            user_parts.append("This is a correction of an earlier task; honour the latest instruction.")
        if include_asr and spec.settled_asr and spec.settled_asr.strip().lower() != spec.objective.strip().lower():
            user_parts.append(f"User's exact words (ASR): {spec.settled_asr}")
        if n_turns and spec.recent_turns:
            turns = spec.recent_turns[-n_turns:]
            user_parts.append("Recent conversation:\n" + "\n".join(f"- {t['role']}: {t['text']}" for t in turns))
        if include_prior and spec.prior_results:
            user_parts.append("Results already spoken to the user:\n" + "\n".join(f"- {r['spoken_answer'][:200]}" for r in spec.prior_results))
        cons = spec.constraints
        if cons.get("answer_format") == "mcq_letter":
            user_parts.append("Answer format: state the chosen option letter first, then one short justification.")
        if cons.get("language") == "zh":
            user_parts.append("Reply in Chinese.")
        user_parts.append(f"Keep spoken_answer under {cons.get('max_words', 60)} words; lead with the conclusion.")

        tools = [s["tool"] for s in skills if s.get("tool")]
        return WorkerRequest(
            task_id=spec.task_id,
            version=spec.version,
            relation=spec.relation.kind,
            objective=spec.objective,
            language=str(cons.get("language") or ""),
            route="llm",
            model=str(self.cfg.get("model", "")),
            messages=[{"role": "system", "content": system}, {"role": "user", "content": "\n\n".join(user_parts)}],
            tools=tools,
            response_schema=self.result_schema,
            generation=dict(self.cfg.get("generation", {"temperature": 0.2, "max_tokens": 800})),
            timeout_ms=int(self.cfg.get("timeout_ms", 60_000)),
            stream_partials=bool(self.cfg.get("stream_partials", False)),
        )

    # ------------------------------------------------------------------ #
    # decisions
    # ------------------------------------------------------------------ #
    _SKILL_DEFAULT = {
        "type": "choice",
        "state": "{objective}",
        "instructions": "Which one skill should handle this request?",
        "criteria": {"none": "No tool skill fits. Answer directly."},
    }
    _ROUTE_DEFAULT = {
        "type": "choice",
        "state": "{objective}",
        "instructions": "Who should do this work? The text is speech recognition and may contain a wrong word.",
        "criteria": {
            "llm": "A question, a lookup, a calculation, a summary or a short piece of writing. No files are created or changed.",
            "agent": "Software work: build, write, change, fix or run a program, a page, a game, a script or files in a project.",
        },
        # without a reachable decision model these rules alone decide whether a coding agent is used
        "fallback": {
            "rules": [
                {"answer": "agent", "regex": ["\\b(?:build|create|make|write|implement|code|develop)\\b.{0,40}\\b(?:app|game|page|website|web ?site|program|script|tool|project|function|component|server|cli|api)\\b"]},
                {"answer": "agent", "regex": ["\\b(?:fix|debug|refactor|run|rerun|add|update|change)\\b.{0,40}\\b(?:bug|tests?|code|repo|repository|build|script|function|file|files|page|app|game)\\b"]},
                {"answer": "agent", "contains": ["做一个", "写一个", "开发", "编写", "网页", "网站", "小游戏", "程序", "脚本", "代码", "修复", "重构"]},
            ],
            "default": "llm",
        },
    }

    _WINDOW_DEFAULT = {
        "type": "choice",
        "state": "Request:\n{objective}\n\nOpen coding-agent window:\n{window}",
        "instructions": "Does this request continue the work in the open coding-agent window?",
        "criteria": {"continue": "It changes, extends, fixes, runs or asks about that window's work.", "new": "Different work, or a question that needs no coding agent."},
        # one window is open and the decision model is silent: a change continues it, a new project does not
        "fallback": {
            "rules": [
                {"answer": "new", "regex": ["\\b(?:new project|new window|start over|from scratch)\\b", "新开", "新的?项目", "另一个程序", "另外写"]},
                {"answer": "continue", "regex": ["\\b(?:add|change|update|fix|make it|also|instead|keep|save|store)\\b", "再|加上|加一个|改成|改一下|不要|优先级|截止|保存|关掉|打开|还在|持久"]},
            ],
            "default": "new",
        },
    }

    _WINDOW_PICK_DEFAULT = {
        "type": "choice",
        "state": "Request:\n{objective}\n\nUser said:\n{user}\n\nOpen coding-agent windows:\n{windows}",
        "instructions": (
            "Several coding-agent windows are open, each with its own project. Does this request continue the work in one of them? "
            "Pick that window only when the request changes, extends, fixes, runs or asks about its project, by name or by topic. "
            "A request for a different project is new, even if it is like one of them."
        ),
        "criteria": {"new": "Different work from every window listed, or a question that needs no coding agent."},
        "fallback": {"default": "new"},
    }

    def _route_fast(self, ctx: HarnessContext, spec: TaskSpec) -> tuple[str, dict[str, Any]] | None:
        """The route when no decision is needed; ``None`` when ``_route`` must ask."""
        agent_cfg = self.cfg.get("agent") or {}
        hint = dict(spec.constraints.get("agent") or {})
        if not agent_cfg.get("enabled", False):
            return "llm", {}
        registry = ctx.extra.get("agent_windows")
        ref = {"task_id": spec.task_id, "version": spec.version}
        if registry is not None and registry.for_task(spec.task_id) is not None:
            ctx.decide("worker", "route_window", rule="task_has_window", **ref)
            return "agent", hint
        if hint.get("window") or hint.get("agent"):
            ctx.decide("worker", "route_window", rule="named", window=hint.get("window"), agent=hint.get("agent"), **ref)
            return "agent", hint
        said = f"{spec.objective} {spec.settled_asr}".lower()
        cues = list(agent_cfg.get("named_cues", _AGENT_CUES)) + _agent_name_cues(ctx.extra.get("agents") or [])
        cue = next((c for c in cues if c and c.lower() in said), "")
        if cue:
            # Explicit agent request (e.g. "ask cursor to write..."); user picked who runs it.
            ctx.decide("worker", "route_window", rule="agent_named", cue=cue, **ref)
            return "agent", hint
        return None

    def _route(self, ctx: HarnessContext, spec: TaskSpec) -> tuple[str, dict[str, Any]]:
        """(route, agent hint). ``agent`` only when the genome enables the coding agent and
        the task belongs to a window, the user named a window or an agent, the request
        continues the window used last, or ``worker.route`` says so."""
        fast = self._route_fast(ctx, spec)
        if fast is not None:
            return fast
        agent_cfg = self.cfg.get("agent") or {}
        hint = dict(spec.constraints.get("agent") or {})
        registry = ctx.extra.get("agent_windows")
        ref = {"task_id": spec.task_id, "version": spec.version}
        horizon = float(agent_cfg.get("continue_window_s", 3600))
        now = time.time()
        recent = sorted((w for w in (registry.windows if registry is not None else []) if now - w.updated <= horizon), key=lambda w: -w.updated)[:4]
        if len(recent) == 1:
            verdict = ctx.decisions.ask("worker.window", default=self._WINDOW_DEFAULT, ref=ref, objective=spec.objective[:600], user=spec.settled_asr[:300], window=_window_desc(recent[0], now))
            if verdict.value == "continue":
                return "agent", {**hint, "window": recent[0].name, "continue": True}
        elif recent:
            # several windows: which one, if any, this continues; the newest is not a default
            by_key = {f"window{w.n}": w for w in recent}
            options = {k: _window_desc(w, now) for k, w in by_key.items()}
            verdict = ctx.decisions.ask("worker.window_pick", default=self._WINDOW_PICK_DEFAULT, options=options, ref=ref, objective=spec.objective[:600], user=spec.settled_asr[:300], windows="\n".join(options.values()))
            if verdict.value in by_key:
                return "agent", {**hint, "window": by_key[verdict.value].name, "continue": True}
        verdict = ctx.decisions.ask(
            "worker.route",
            default=self._ROUTE_DEFAULT,
            ref={"task_id": spec.task_id, "version": spec.version},
            objective=spec.objective[:600],
            user=spec.settled_asr[:300],
            kind=spec.kind,
        )
        return ("agent" if verdict.value == "agent" else "llm"), hint

    def _agent_request(self, ctx: HarnessContext, spec: TaskSpec, hint: dict[str, Any] | None = None) -> WorkerRequest:
        """The coding agent gets the user's own request, not a model's paraphrase of it,
        plus what it needs to hand back something speakable."""
        agent_cfg = self.cfg.get("agent") or {}
        hint = hint or {}
        lang = "Chinese" if spec.constraints.get("language") == "zh" else "the user's language"
        brief = (self.agent_brief or _DEFAULT_AGENT_BRIEF).strip().replace("{language}", lang).replace("{max_words}", str(spec.constraints.get("max_words", 60)))
        parts = [f"Task: {spec.objective}"]
        if spec.relation.kind == "refine":
            parts.append("This corrects or adds to work already in this workspace; an earlier run was stopped so you can take it into account. Lines that start with 'Earlier request, now corrected:' are the history, newest first. Keep every requirement in that history that this correction does not contradict, including additions from earlier rounds. Change only what the correction asks for. Do not drop an earlier addition because this message does not repeat it.")
        elif hint.get("window") and hint.get("window") != "new":
            parts.append("This continues your earlier work in this conversation and workspace.")
        if spec.settled_asr and spec.settled_asr.strip().lower() != spec.objective.strip().lower():
            parts.append(f"User's exact words (speech recognition, may contain a wrong word): {spec.settled_asr}")
        return WorkerRequest(
            task_id=spec.task_id,
            version=spec.version,
            relation=spec.relation.kind,
            objective=spec.objective,
            language=str(spec.constraints.get("language") or ""),
            route="agent",
            model=str(agent_cfg.get("model", "")),
            agent={k: v for k, v in hint.items() if v},
            messages=[{"role": "system", "content": brief}, {"role": "user", "content": "\n\n".join(parts)}],
            response_schema=self.result_schema,
            timeout_ms=int(agent_cfg.get("timeout_ms", self.cfg.get("timeout_ms", 300_000))),
            stream_partials=True,
        )

    def _select_skills(self, ctx: HarnessContext, spec: TaskSpec) -> list[dict[str, Any]]:
        cap = int(self.cfg.get("max_skills", 3))
        options = {s["name"]: _skill_blurb(s) for s in self.skills if _skill_blurb(s)}
        if len(options) >= 2:
            verdict = ctx.decisions.ask(
                "worker.skill",
                default=self._SKILL_DEFAULT,
                options=options,
                ref={"task_id": spec.task_id, "version": spec.version},
                objective=spec.objective[:600],
                user=spec.settled_asr[:300],
                kind=spec.kind,
            )
            if verdict.value and verdict.value != "none":
                return [s for s in self.skills if s["name"] == verdict.value][:cap]
        low = spec.objective.lower()
        chosen = []
        for s in self.skills:
            if any(t in low for t in s["triggers"]) or (spec.kind in [k.strip() for k in s["kinds"] if k.strip()]):
                chosen.append(s)
        return chosen[:cap]

    # ------------------------------------------------------------------ #
    def parse_response(self, spec: TaskSpec, raw: dict[str, Any], latency_ms: int) -> WorkerResult:
        if raw.get("error"):
            return WorkerResult(task_id=spec.task_id, version=spec.version, status="error", error=str(raw["error"]), latency_ms=latency_ms, raw=raw)
        content = raw.get("content") or ""
        obj = _extract_json(content) if isinstance(content, str) else (content if isinstance(content, dict) else {})
        spoken = str(obj.get("spoken_answer") or "").strip()
        # the model may emit "sources": null / a bare string; never let the result parser raise
        srcs = obj.get("sources")
        if isinstance(srcs, str):
            srcs = [srcs]
        elif not isinstance(srcs, list):
            srcs = []
        if not spoken:
            # fall back to plain text content so the user still gets an answer
            spoken = _first_sentences(content if isinstance(content, str) else "", int(spec.constraints.get("max_words", 60)))
            if not spoken:
                return WorkerResult(task_id=spec.task_id, version=spec.version, status="error", error="empty_backend_answer", latency_ms=latency_ms, raw=raw)
        return WorkerResult(
            task_id=spec.task_id,
            version=spec.version,
            status="ok",
            spoken_answer=spoken,
            summary=str(obj.get("summary") or ""),
            reasoning=str(obj.get("reasoning") or ""),
            confidence=_maybe_float(obj.get("confidence")),
            sources=[str(s) for s in srcs if s],
            tool_calls=list(raw.get("tool_calls", [])),
            latency_ms=latency_ms,
            raw={k: v for k, v in raw.items() if k != "content"},
        )


# words by which a user hands work to a work agent (worker/config.json agent.named_cues); the
# installed agents' own names are added at run time
_AGENT_CUES = ("agent", "智能体", "编程助手", "coding agent", "work agent")
_NAME_NOISE = {"app", "cli", "desktop", "agent", "code"}


def _window_desc(w: Any, now: float) -> str:
    """Format a window summary: ``window 2 (2048 game): build a 2048 game (idle, 3 min) last result: added score``."""
    idle = max(0, int((now - w.updated) // 60))
    last = w.turns[-1] if w.turns else {}
    did = str(last.get("prompt") or w.title or "")[:140]
    said = str(last.get("spoken") or "")[:120]
    return f"{w.display}: {did} ({w.state}, idle {idle} min)" + (f" last result: {said}" if said else "")


def _agent_name_cues(names: list[str]) -> list[str]:
    """``["dsh-app", "cursor"]`` -> ``["dsh-app", "dsh", "cursor"]``: what a user calls them."""
    out: list[str] = []
    for n in names:
        n = str(n).lower()
        out += [n] + [p for p in re.split(r"[-_\s]+", n) if len(p) >= 3 and p not in _NAME_NOISE]
    return list(dict.fromkeys(out))

_DEFAULT_AGENT_BRIEF = """You are the coding agent behind a real-time voice assistant. The assistant is talking live to the user and has delegated one software task to you. Work strictly inside the current directory.

When finished, end your final message with a single line starting with `SPOKEN:` followed by what the assistant should say to the user: one or two short plain sentences in {language}, under {max_words} words, conclusion first, with no markdown, no file paths, and no code."""


def _skill_blurb(skill: dict[str, Any]) -> str:
    tool = skill.get("tool") if isinstance(skill.get("tool"), dict) else {}
    fn = tool.get("function") if isinstance(tool.get("function"), dict) else {}
    desc = str(fn.get("description") or "").strip()
    if desc:
        return desc.split(".")[0][:180]
    return str(skill.get("name") or "")


def _extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text.split("\n", 1)[1] if "\n" in text else text
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        pass
    m = _JSON_BLOCK.search(text)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    return {}


def _first_sentences(text: str, max_words: int) -> str:
    words = text.strip().split()
    return " ".join(words[:max_words])


def _maybe_float(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _maybe_json(v: str | None) -> dict[str, Any] | None:
    if not v:
        return None
    try:
        obj = json.loads(v)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None
