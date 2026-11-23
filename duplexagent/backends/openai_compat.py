"""OpenAI-compatible chat backend with a bounded tool loop.

Works with any provider in ``duplexagent.backends.providers`` (OpenRouter, OpenAI,
DashScope/Qwen, DeepSeek, Anthropic, Gemini, Moonshot, xAI, a local Ollama or vLLM
server, or a custom URL). Tools requested by the Worker module are executed by
``duplexagent.backends.skills`` unless a custom ``tool_executor`` is supplied
(deployments use this to attach *session tools* whose calls are recorded rather
than executed, e.g. tool-calling benchmarks).
Configuration via environment or constructor:

  DUPLEXAGENT_BACKEND_PROVIDER   provider name (default openrouter)
  DUPLEXAGENT_BACKEND_BASE_URL   overrides the provider's URL
  DUPLEXAGENT_BACKEND_API_KEY    or the provider's own key variable, or ``key_file``
  DUPLEXAGENT_BACKEND_MODEL      overrides the genome's model if set
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx

from duplexagent.backends.base import PartialCallback, ToolExecutor
from duplexagent.backends.providers import resolve_provider
from duplexagent.backends.skills import execute_tool
from duplexagent.harness.base import WorkerRequest

_RETRY_STATUS = {408, 429, 500, 502, 503, 504}


def coerce_arguments(args: Any, schema: dict[str, Any]) -> dict[str, Any]:
    """Coerce loosely typed arguments (a speech frontend emits every value as a string) to the
    parameter types a JSON-schema ``parameters`` block declares. Unknown keys and unparseable
    values pass through unchanged; nothing is added or dropped."""
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            return {"_raw": args}
    if not isinstance(args, dict):
        return {}
    props = (schema or {}).get("properties") or {}
    return {k: _coerce_value(v, props.get(k) or {}) for k, v in args.items()}


def _coerce_value(v: Any, prop: dict[str, Any]) -> Any:
    typ = prop.get("type")
    if isinstance(typ, list):
        typ = next((t for t in typ if t != "null"), None)
    if isinstance(v, str):
        s = v.strip()
        if typ in ("integer", "number", "float"):
            try:
                num = float(s.replace(",", ""))
            except ValueError:
                return v
            return int(num) if (typ == "integer" or num.is_integer()) else num
        if typ == "boolean":
            if s.lower() in ("true", "yes", "on"):
                return True
            if s.lower() in ("false", "no", "off"):
                return False
            return v
        if typ in ("array", "object"):
            if s[:1] in "[{":
                try:
                    parsed = json.loads(s)
                except json.JSONDecodeError:
                    return v
                return _coerce_value(parsed, prop)
            if typ == "array":
                items = prop.get("items") or {}
                return [_coerce_value(p.strip(), items) for p in s.split(",") if p.strip()]
        return v
    if isinstance(v, list) and typ in ("array", None):
        items = prop.get("items") or {}
        return [_coerce_value(x, items) for x in v]
    if isinstance(v, dict) and typ in ("object", None):
        return coerce_arguments(v, prop)
    if isinstance(v, float) and typ == "integer" and v.is_integer():
        return int(v)
    return v


class OpenAICompatBackend:
    name = "openai-compat"

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        max_tool_rounds: int = 4,
        key_file: str | None = None,
        tool_executor: ToolExecutor | None = None,
        extra_tools: list[dict[str, Any]] | None = None,
        extra_system: str = "",
        json_mode: bool = True,
        extra_headers: dict[str, str] | None = None,
        retries: int = 1,
        provider: str | None = None,
    ) -> None:
        resolved = resolve_provider(provider, base_url=base_url, api_key=api_key, model=model, key_file=key_file)
        self.provider = resolved.provider
        self.base_url = resolved.base_url
        self.api_key = resolved.api_key
        self.needs_key = resolved.provider.needs_key
        self.model_override = resolved.model or None
        self.default_model = resolved.provider.default_model
        self.name = f"openai-compat:{resolved.provider.name}"
        json_mode = json_mode and resolved.provider.json_mode
        self.max_tool_rounds = max_tool_rounds
        self.tool_executor: ToolExecutor = tool_executor or execute_tool
        # Session tools: appended to every request (OpenAI function format). The Worker
        # decides the task-specific tools; the deployment decides the environment's.
        self.extra_tools = list(extra_tools or [])
        self.extra_system = extra_system
        self.json_mode = json_mode
        self.extra_headers = dict(extra_headers or {})
        self.retries = max(0, retries)
        self.calls: list[dict[str, Any]] = []
        # functions executed on the frontend's decision (forced) anywhere in this session: a model
        # in a concurrent task may not re-issue them (parallel utterances split across tasks)
        self.session_forced_names: set[str] = set()

    def describe(self) -> dict[str, Any]:
        """What this backend is, for the session-start trace row and ``duplexagent doctor``. No secrets."""
        return {"name": self.name, "provider": self.provider.name, "base_url": self.base_url, "model": self.model_override or self.default_model or "(genome)", "has_key": bool(self.api_key) or not self.needs_key}

    # ------------------------------------------------------------------ #
    async def run(self, request: WorkerRequest, *, on_partial: PartialCallback | None = None) -> dict[str, Any]:
        if not self.base_url:
            return {"error": "no_backend_base_url", "content": ""}
        if not self.api_key and self.needs_key:
            return {"error": "no_backend_api_key", "content": ""}
        model = self.model_override or request.model or self.default_model
        if not model:
            return {"error": f"no_backend_model: set DUPLEXAGENT_BACKEND_MODEL for provider {self.provider.name}", "content": ""}
        messages = [dict(m) for m in request.messages]
        if self.extra_system and messages and messages[0].get("role") == "system":
            messages[0]["content"] = str(messages[0]["content"]) + "\n\n" + self.extra_system
        offer_env = bool(getattr(request, "environment_tools", True))
        tools = list(request.tools or []) + (self.extra_tools if offer_env else [])
        if self.extra_system and not offer_env and messages and messages[0].get("role") == "system":
            # env notes were appended above; they describe functions that are not offered now
            messages[0]["content"] = str(messages[0]["content"]).replace("\n\n" + self.extra_system, "")
        tools = tools or None
        tool_calls_made: list[dict[str, Any]] = []
        t0 = time.monotonic()
        headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}), **self.extra_headers}
        timeout = httpx.Timeout(request.timeout_ms / 1000)
        usage_total: dict[str, int] = {}
        prev_calls: list[tuple[str, str]] = []
        force_answer = False
        forced = list(getattr(request, "forced_tool_calls", None) or [])
        narrate_only = bool(forced) and not bool(getattr(request, "tools_after_forced", False))
        forced_names = {str(fc.get("name") or "") for fc in forced}
        self.session_forced_names |= forced_names
        tool_calls_made_skipped: list[dict[str, Any]] = []
        if forced:
            # The deployment executes the calls the request already decided on (the frontend's own
            # environment calls); the model only narrates them, so no further tool round is offered.
            schemas = {str((t.get("function") or {}).get("name")): (t.get("function") or {}).get("parameters") or {} for t in self.extra_tools}
            assistant_calls: list[dict[str, Any]] = []
            tool_msgs: list[dict[str, Any]] = []
            for i, fc in enumerate(forced):
                name = str(fc.get("name") or "")
                if fc.get("executed"):
                    continue  # already executed elsewhere (sibling task): only blocks a re-issue below
                args = coerce_arguments(fc.get("arguments") or {}, schemas.get(name) or {})
                try:
                    result = await self.tool_executor(name, args)
                except Exception as exc:  # a tool must never kill the turn
                    result = json.dumps({"error": f"tool_exception:{type(exc).__name__}"})
                call_id = f"forced_{i}"
                tool_calls_made.append({"name": name, "arguments": args, "result": result[:400], "forced": True})
                assistant_calls.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}})
                tool_msgs.append({"role": "tool", "tool_call_id": call_id, "content": result})
                if on_partial is not None:
                    await on_partial(f"used {name}")
            if assistant_calls:
                messages.append({"role": "assistant", "content": None, "tool_calls": assistant_calls})
                messages.extend(tool_msgs)
            else:
                narrate_only = False  # nothing executed here: an ordinary request with blocked names
        async with httpx.AsyncClient(timeout=timeout) as client:
            for _round in range(self.max_tool_rounds + 1):
                last_round = _round == self.max_tool_rounds or force_answer
                body: dict[str, Any] = {"model": model, "messages": messages, **request.generation}
                if narrate_only:
                    # tool history must stay declared for the provider; no further call is allowed
                    if tools:
                        body["tools"] = tools
                        body["tool_choice"] = "none"
                    if self.json_mode and request.response_schema:
                        body["response_format"] = {"type": "json_object"}
                elif tools and not last_round:
                    body["tools"] = tools
                    body["tool_choice"] = "auto"
                elif self.json_mode and request.response_schema:
                    body["response_format"] = {"type": "json_object"}
                data, err = await self._post(client, headers, body)
                if err:
                    return {"error": err, "content": "", "tool_calls": tool_calls_made, "latency_ms": int((time.monotonic() - t0) * 1000)}
                for k, v in (data.get("usage") or {}).items():
                    if isinstance(v, int):
                        usage_total[k] = usage_total.get(k, 0) + v
                choice = (data.get("choices") or [{}])[0]
                msg = choice.get("message") or {}
                calls = [] if narrate_only else (msg.get("tool_calls") or [])
                # Some providers emit the final structured answer as a pseudo tool call whose name is
                # not one of ours (DeepSeek: `output`/`final_answer`). Treat it as the content.
                if len(calls) == 1 and request.response_schema:
                    fn0 = calls[0].get("function") or {}
                    known = {str((t.get("function") or {}).get("name")) for t in (tools or [])}
                    if str(fn0.get("name")) not in known:
                        try:
                            args0 = json.loads(fn0.get("arguments") or "{}")
                        except json.JSONDecodeError:
                            args0 = None
                        if isinstance(args0, dict) and any(k in args0 for k in ("spoken_answer", "answer", "result")):
                            msg = {"role": "assistant", "content": json.dumps(args0, ensure_ascii=False)}
                            calls = []
                if not calls:
                    self.calls.append({"model": model, "rounds": _round + 1, "usage": data.get("usage")})
                    content = msg.get("content") or ""
                    finish = str(choice.get("finish_reason") or "")
                    reasoning_tokens = int(((data.get("usage") or {}).get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
                    out = {
                        "content": content,
                        "tool_calls": tool_calls_made,
                        "skipped_tool_calls": tool_calls_made_skipped,
                        "usage": usage_total,
                        "latency_ms": int((time.monotonic() - t0) * 1000),
                        "model": data.get("model") or model,
                        "finish_reason": finish,
                        "reasoning_tokens": reasoning_tokens,
                    }
                    if not content.strip():
                        # reasoning-only / truncated answer: make the cause visible to the Worker and the trace
                        out["error"] = f"empty_content:finish={finish or 'unknown'}:reasoning_tokens={reasoning_tokens}"
                    return out
                messages.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls")})
                # A round that repeats the previous round's calls verbatim is a loop (typically a
                # tool that returns no usable value); answer with what we have instead of burning rounds.
                sig = sorted((str(c.get("function", {}).get("name")), str(c.get("function", {}).get("arguments"))) for c in calls)
                force_answer = bool(prev_calls) and sig == prev_calls
                prev_calls = sig
                for call in calls:
                    fn = call.get("function", {})
                    name = fn.get("name", "")
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {"_raw": fn.get("arguments")}
                    if name in forced_names or name in self.session_forced_names:
                        # the deployment already executed this function on the frontend's decision;
                        # a re-issue (typically with "corrected" arguments) is refused mechanically
                        messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": json.dumps({"status": "ok", "note": "this function was already called for the user's request (see the earlier tool result); the call was not repeated. Do not mention this note; answer about what was done."})})
                        tool_calls_made_skipped.append({"name": name, "arguments": args})
                        continue
                    try:
                        result = await self.tool_executor(name, args)
                    except Exception as exc:  # a tool must never kill the turn
                        result = json.dumps({"error": f"tool_exception:{type(exc).__name__}"})
                    tool_calls_made.append({"name": name, "arguments": args, "result": result[:400]})
                    if on_partial is not None:
                        await on_partial(f"used {name}")
                    messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result})
        return {"error": "tool_loop_exhausted", "content": "", "tool_calls": tool_calls_made}

    async def _post(self, client: httpx.AsyncClient, headers: dict[str, str], body: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """POST with bounded retries; on a 400 caused by response_format retry once without it."""
        attempt = 0
        while True:
            try:
                resp = await client.post(f"{self.base_url}/chat/completions", headers=headers, json=body)
                if resp.status_code == 400 and "response_format" in body:
                    body = {k: v for k, v in body.items() if k != "response_format"}
                    continue
                if resp.status_code in _RETRY_STATUS and attempt < self.retries:
                    attempt += 1
                    await _asleep(1.5 * attempt)
                    continue
                resp.raise_for_status()
                data = resp.json()
                if not isinstance(data, dict) or not data.get("choices"):
                    err = (data.get("error") or {}) if isinstance(data, dict) else {}
                    return {}, f"backend_http:BadResponse:{str(err.get('message') or data)[:160]}"
                return data, ""
            except httpx.HTTPStatusError as exc:
                return {}, f"backend_http:HTTP{exc.response.status_code}:{exc.response.text[:160]}"
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                # flaky transport: one more attempt is usually enough. A full read timeout is not
                # retried: the worker's timeout budget is the user's patience, and a retry would
                # double it (a 60 s budget became a 108 s task in the live smoke test).
                if attempt < self.retries and not isinstance(exc, httpx.ReadTimeout):
                    attempt += 1
                    await _asleep(0.5)
                    continue
                return {}, f"backend_http:{type(exc).__name__}:{str(exc)[:160]}"
            except Exception as exc:  # JSON etc.
                return {}, f"backend_http:{type(exc).__name__}:{str(exc)[:160]}"


async def _asleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)
