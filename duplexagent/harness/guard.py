"""Guard: protected runtime checks applied to every command before it reaches
the frontend. Not an edit surface. Enforces:

- frontend-safety constraints from capabilities (ASCII, max output chars)
- no secrets / API keys leak into payloads
- no benchmark-label fields ever reach the frontend (anti-cheating)
- payload JSON-serialisable and bounded
"""

from __future__ import annotations

import json
import re
from typing import Any

from duplexagent.core.capabilities import FrontendCapabilities
from duplexagent.core.events import FrontendCommand
from duplexagent.harness.textutil import to_ascii

_SECRET = re.compile(r"(sk-[A-Za-z0-9]{8,}|api[_-]?key\s*[:=]\s*\S+|Bearer\s+[A-Za-z0-9._-]{12,})", re.I)
FORBIDDEN_KEYS = {"expected_path", "expected_route", "gold", "label", "answer_key", "scenario_id", "reference_answer"}


class GuardViolation(RuntimeError):
    pass


class Guard:
    def __init__(self, caps: FrontendCapabilities) -> None:
        self.caps = caps
        self.violations: list[dict[str, Any]] = []

    def check(self, cmd: FrontendCommand) -> FrontendCommand:
        if cmd.type in {"handoff_result", "inject_context", "request_response", "configure"}:
            for key in _walk_keys(cmd.payload):
                if key in FORBIDDEN_KEYS:
                    raise GuardViolation(f"benchmark label key '{key}' in frontend payload")
            for key in _walk_keys(cmd.session_params):
                if key in FORBIDDEN_KEYS:
                    raise GuardViolation(f"benchmark label key '{key}' in session params")
            try:
                blob = json.dumps(cmd.payload, ensure_ascii=False) + json.dumps(cmd.session_params, ensure_ascii=False) + cmd.text + cmd.instructions
            except (TypeError, ValueError) as exc:
                raise GuardViolation(f"frontend payload is not JSON-serialisable: {exc}") from None
            if _SECRET.search(blob):
                raise GuardViolation("secret-like token in frontend payload")
            if self.caps.ascii_only:
                cmd = cmd.model_copy(
                    update={
                        "payload": json.loads(to_ascii(json.dumps(cmd.payload, ensure_ascii=False))),
                        "text": to_ascii(cmd.text),
                        "instructions": to_ascii(cmd.instructions),
                    }
                )
            if cmd.type == "handoff_result":
                serialized = json.dumps(cmd.payload, ensure_ascii=False)
                if len(serialized) > self.caps.max_tool_output_chars * 2:
                    self.violations.append({"type": "oversize_payload", "chars": len(serialized)})
                    cmd = cmd.model_copy(update={"payload": _truncate(cmd.payload, self.caps.max_tool_output_chars)})
        return cmd


def _walk_keys(obj: Any):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_keys(v)


def _truncate(payload: dict[str, Any], max_chars: int) -> dict[str, Any]:
    out = {}
    for k, v in payload.items():
        out[k] = v[: max_chars // 2] if isinstance(v, str) else v
    return out
