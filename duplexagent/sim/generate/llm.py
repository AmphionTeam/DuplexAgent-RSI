"""Chat helper for the offline generators: the content bank and the Exam Planner.

Kept apart from the Worker on purpose. These calls are not part of a live
session and must not run inside one.

Key / endpoint resolution follows :class:`duplexagent.live.config.LiveConfig`
(OpenRouter key file) unless ``DUPLEXAGENT_GEN_*`` overrides are set.

    DUPLEXAGENT_GEN_MODEL      default deepseek/deepseek-v4-flash-0731 (the deployment backend)
    DUPLEXAGENT_GEN_BASE_URL   default https://openrouter.ai/api/v1
    DUPLEXAGENT_GEN_API_KEY    default: LiveConfig().api_key()
"""

from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

import httpx

DEFAULT_MODEL = "deepseek/deepseek-v4-flash-0731"


@dataclass
class LLM:
    model: str = field(default_factory=lambda: os.environ.get("DUPLEXAGENT_GEN_MODEL", DEFAULT_MODEL))
    base_url: str = field(default_factory=lambda: os.environ.get("DUPLEXAGENT_GEN_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/"))
    api_key: str = ""
    temperature: float = 0.7
    max_tokens: int = 4000
    timeout_s: float = 120.0
    retries: int = 3
    reasoning: bool = False  # deepseek-v4 reasons by default via OpenRouter; off = 10x faster, no empty content
    n_calls: int = 0
    n_prompt_tokens: int = 0
    n_completion_tokens: int = 0
    log: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.api_key:
            self.api_key = os.environ.get("DUPLEXAGENT_GEN_API_KEY", "")
        if not self.api_key:
            try:
                from duplexagent.live.config import LiveConfig

                self.api_key = LiveConfig().api_key()
            except Exception:
                self.api_key = ""

    def available(self) -> bool:
        return bool(self.api_key)

    def chat(self, messages: list[dict[str, str]], *, temperature: float | None = None, max_tokens: int | None = None, tag: str = "") -> str:
        body: dict[str, Any] = {"model": self.model, "messages": messages, "temperature": self.temperature if temperature is None else temperature, "max_tokens": max_tokens or self.max_tokens}
        if not self.reasoning:
            body["reasoning"] = {"enabled": False}
        last = ""
        for attempt in range(self.retries):
            t0 = time.monotonic()
            try:
                with httpx.Client(timeout=httpx.Timeout(self.timeout_s)) as client:
                    r = client.post(f"{self.base_url}/chat/completions", headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}, json=body)
                if r.status_code >= 500 or r.status_code == 429:
                    last = f"http {r.status_code}"
                    time.sleep(2.0 * (attempt + 1))
                    continue
                r.raise_for_status()
                data = r.json()
                msg = ((data.get("choices") or [{}])[0]).get("message") or {}
                content = msg.get("content") or ""
                usage = data.get("usage") or {}
                self.n_calls += 1
                self.n_prompt_tokens += int(usage.get("prompt_tokens") or 0)
                self.n_completion_tokens += int(usage.get("completion_tokens") or 0)
                self.log.append({"tag": tag, "s": round(time.monotonic() - t0, 1), "usage": usage, "finish": ((data.get("choices") or [{}])[0]).get("finish_reason")})
                if content.strip():
                    return content
                last = "empty content"
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last = f"{type(exc).__name__}"
                time.sleep(2.0 * (attempt + 1))
        raise RuntimeError(f"llm chat failed after {self.retries} attempts: {last}")

    def chat_json(self, system: str, user: str, *, tag: str = "", **kw: Any) -> Any:
        """Chat and parse the (first) JSON value in the reply."""
        content = self.chat([{"role": "system", "content": system}, {"role": "user", "content": user}], tag=tag, **kw)
        return parse_json(content)

    def map(self, fn: Callable[[Any], Any], items: Iterable[Any], *, workers: int = 8) -> list[Any]:
        """Parallel helper; exceptions are returned in place (callers filter)."""
        items = list(items)

        def safe(x: Any) -> Any:
            try:
                return fn(x)
            except Exception as exc:  # noqa: BLE001
                return exc

        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            return list(ex.map(safe, items))

    def usage(self) -> dict[str, Any]:
        return {"model": self.model, "calls": self.n_calls, "prompt_tokens": self.n_prompt_tokens, "completion_tokens": self.n_completion_tokens}


def parse_json(text: str) -> Any:
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m.group(1).strip()
    try:
        return json.loads(t)
    except Exception:
        pass
    # outermost array or object
    for a, b in (("[", "]"), ("{", "}")):
        i, j = t.find(a), t.rfind(b)
        if i >= 0 and j > i:
            try:
                return json.loads(t[i : j + 1])
            except Exception:
                continue
    raise ValueError(f"no JSON in reply: {t[:200]!r}")
