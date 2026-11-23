"""Policy: what the frontend is told.

Composes the frontend system instructions from the genome:
  genome/policy/instructions.md   identity + Direct/Delegate protocol
  genome/policy/tools.json        the delegation tool family (spawn_task, refine_task, cancel_task, task_status)
  genome/policy/exemplars.jsonl   Direct/Delegate exemplars rendered into the prompt
  genome/policy/config.json       rendering knobs (n_exemplars, ascii, marker protocol)
  genome/policy/session.json      frontend session parameters (turn detection, voice, the response
                                  the adapter requests after a tool output / result injection);
                                  see PolicyModule.session_params for the whitelist

For frontends without a function-call channel the same tools are
rendered as a text-marker protocol the model writes inside its own transcript.
"""

from __future__ import annotations

import json
from typing import Any

from duplexagent.core.capabilities import FrontendCapabilities
from duplexagent.harness.base import Genome, PolicyModule
from duplexagent.harness.textutil import to_ascii


class Policy(PolicyModule):
    def __init__(self, genome: Genome) -> None:
        super().__init__(genome)
        self.cfg = genome.json("policy")
        self._tools = genome.json("policy", "tools.json", {"tools": []})
        self._exemplars = genome.jsonl("policy", "exemplars.jsonl")
        self._instructions = genome.text("policy", "instructions.md")
        self._session = genome.json("policy", "session.json", {})

    def session_params(self, caps: FrontendCapabilities) -> dict[str, Any]:
        """``policy/session.json`` as is; a per-frontend block ``{"by_frontend": {"<caps.name>": {...}}}``
        is merged over the top-level keys so one genome can address several frontends."""
        out = {k: v for k, v in self._session.items() if k != "by_frontend"}
        out.update((self._session.get("by_frontend") or {}).get(caps.name) or {})
        return out

    # -- tools -------------------------------------------------------------
    def frontend_tools(self, caps: FrontendCapabilities) -> list[dict[str, Any]]:
        tools = [dict(t) for t in self._tools.get("tools", [])]
        if not caps.native_function_calls:
            return []  # rendered as text protocol instead
        if caps.ascii_only:
            tools = json.loads(to_ascii(json.dumps(tools, ensure_ascii=False)))
        return tools

    def tool_choice(self, caps: FrontendCapabilities) -> str:
        return str(self._tools.get("tool_choice", "auto"))

    def handoff_tool_names(self) -> set[str]:
        names = {t["name"] for t in self._tools.get("tools", [])}
        names.update(self._tools.get("aliases", {}).keys())
        return names

    def aliases(self) -> dict[str, str]:
        return dict(self._tools.get("aliases", {}))

    def text_marker(self) -> tuple[str, str]:
        m = self.cfg.get("text_marker", {})
        return (m.get("open", "<delegate>"), m.get("close", "</delegate>"))

    # -- instructions ------------------------------------------------------
    def frontend_instructions(self, caps: FrontendCapabilities) -> str:
        parts = [self._instructions.strip()]
        n = int(self.cfg.get("n_exemplars", 8))
        if n and self._exemplars:
            parts.append(self._render_exemplars(self._exemplars[:n]))
        if not caps.native_function_calls and caps.text_marker_handoff:
            parts.append(self._render_marker_protocol())
        text = "\n\n".join(p for p in parts if p)
        if caps.ascii_only:
            text = to_ascii(text)
        return text

    def _render_exemplars(self, rows: list[dict[str, Any]]) -> str:
        lines = ["## Examples"]
        for r in rows:
            path = r.get("path", "direct").upper()
            if path == "DELEGATE":
                lines.append(f'User: "{r["user"]}" -> call {r.get("tool", "spawn_task")}(objective="{r.get("objective", r["user"])}")')
            else:
                lines.append(f'User: "{r["user"]}" -> answer directly')
        return "\n".join(lines)

    def _render_marker_protocol(self) -> str:
        op, cl = self.text_marker()
        tools = self._tools.get("tools", [])
        lines = [
            "## Delegation protocol (text)",
            "You have no function-call channel. To delegate, write exactly one line in your response:",
            f'{op}{{"tool": "spawn_task", "objective": "<the user\'s request in full>"}}{cl}',
            "Then continue speaking briefly (an acknowledgement) or stay quiet. Never read the marker aloud.",
            "Available tools: " + ", ".join(t["name"] for t in tools) + ".",
            "When you receive a line starting with [TASK RESULT], speak that result to the user in your own words.",
        ]
        return "\n".join(lines)
