"""Demo policy: routing for a strong speech frontend, bilingual exemplars.

Direct for what the speech model knows, environment functions called natively when they
fit, spawn_task for MCQ / news / builds / anything no listed function covers. Exemplars
use four paths: ``direct``, ``function``, ``nofit``, ``delegate``.
"""

from __future__ import annotations

from typing import Any

from duplexagent.core.capabilities import FrontendCapabilities
from duplexagent.harness.policy import Policy


class PolicyOverride(Policy):
    def _render_exemplars(self, rows: list[dict[str, Any]]) -> str:
        lines = ["## Examples"]
        for r in rows:
            path = str(r.get("path", "direct")).lower()
            user = r["user"]
            # Optional context (e.g. "window 1 (snake game) is running") and spoken reply.
            ctx = f'({r["context"]}) ' if r.get("context") else ""
            say = f', then say: "{r["say"]}"' if r.get("say") else ""
            if path == "delegate":
                win = f', window="{r["window"]}"' if r.get("window") else ""
                lines.append(f'{ctx}User: "{user}" -> call {r.get("tool", "spawn_task")}(objective="{r.get("objective", user)}"{win}){say}')
            elif path == "function":
                lines.append(f'{ctx}User: "{user}" -> if a function such as {r.get("tool")} is listed, call it yourself with the spoken arguments: {r.get("objective", "")}; do not use spawn_task')
            elif path == "nofit":
                lines.append(f'{ctx}User: "{user}" (only {r.get("tool")} is listed, and {r.get("objective", "it does not fit")}) -> no function fits: call nothing, answer directly')
            elif path == "relay":
                lines.append(f'{ctx}-> say: "{r.get("say", "")}"')
            else:
                lines.append(f'{ctx}User: "{user}" -> answer directly' + (f': "{r["say"]}"' if r.get("say") else ""))
        return "\n".join(lines)

    def frontend_instructions(self, caps: FrontendCapabilities) -> str:
        text = super().frontend_instructions(caps)
        routing_check = (
            "## Final routing check / 最后再判一次\n"
            "Before you speak, decide once, in the user's language: "
            "(1) a listed function does exactly this and every required argument was spoken "
            "-> call that function now (get_weather for weather; perform for a body action the user asked for: "
            "dance, wave, bow, clap, shrug, think, cheer, pose, laugh). Never refuse perform, and never say you have no body; "
            "(2) a multiple-choice question, live information, a search or news, a multi-step calculation, "
            "a build, or an external action no function covers -> call spawn_task now with the complete request; "
            "(3) otherwise answer directly, including greetings, identity, and a question you can answer confidently "
            "from knowledge — even if a listed function merely resembles the request or lacks a stated argument. "
            "A question you can answer is not a reason to call spawn_task. "
            "While a task runs, a second request a listed function covers is a direct function call, not spawn_task. "
            "A vague 'change something' is not a cancellation: keep the task running and ask for the detail."
        )
        return f"{text}\n\n{routing_check}"
