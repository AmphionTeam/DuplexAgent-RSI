"""Tool environment behind the worker's skills in the demo and the front-desk voice.

Every call is reported on an event bus (``emit``) so the UI can show tool cards live:
``tool.started`` / ``tool.finished``, or ``tool.deduped`` for a repeat answered from cache.

  calculate    exact arithmetic (duplexagent.backends.skills.safe_eval)
  get_weather  Open-Meteo geocoding + forecast (no key)
  web_search   Bocha web search (api.bochaai.com)
  get_news     Bocha web search with a freshness window, headline-shaped

``cfg`` only needs ``bocha_key()``.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from typing import Any, Awaitable, Callable

import httpx

from duplexagent.backends.skills import get_weather as _open_meteo_weather
from duplexagent.backends.skills import safe_eval

Emit = Callable[[str, dict[str, Any]], Awaitable[None]]

BOCHA_URL = "https://api.bochaai.com/v1/web-search"
_FRESHNESS = {"noLimit", "oneDay", "oneWeek", "oneMonth", "oneYear"}


async def _noop_emit(kind: str, data: dict[str, Any]) -> None:
    return None


class DemoToolExecutor:
    def __init__(self, cfg: Any, *, emit: Emit | None = None, session_id: str = "") -> None:
        self.cfg = cfg
        self.emit = emit or _noop_emit
        self.session_id = session_id
        self.calls: list[dict[str, Any]] = []
        self._recent: dict[tuple[str, str], tuple[float, str]] = {}

    # ------------------------------------------------------------------ #
    async def __call__(self, name: str, arguments: dict[str, Any]) -> str:
        # Idempotency: the worker LLM sometimes re-issues an identical call after a successful
        # one (the same search twice). Same call within the TTL -> same result.
        key = (name, json.dumps(arguments, sort_keys=True, ensure_ascii=False))
        hit = self._recent.get(key)
        if hit is not None and time.monotonic() - hit[0] < 120:
            await self.emit("tool.deduped", {"name": name, "arguments": arguments})
            try:
                prev = json.loads(hit[1])
                if isinstance(prev, dict):
                    prev["note"] = "This exact call was already executed a moment ago; here is the same result. Do not call it again: answer the user now."
                    return json.dumps(prev, ensure_ascii=False)
            except Exception:
                pass
            return hit[1]
        call_id = uuid.uuid4().hex[:8]
        t0 = time.monotonic()
        await self.emit("tool.started", {"call_id": call_id, "name": name, "arguments": arguments})
        fn = getattr(self, f"tool_{name}", None)
        if fn is None:
            result = json.dumps({"error": f"unknown tool {name}"})
        else:
            try:
                result = await fn(arguments, call_id)
            except Exception as exc:  # a tool must never kill the turn
                result = json.dumps({"error": f"tool_exception:{type(exc).__name__}:{str(exc)[:120]}"})
        ms = int((time.monotonic() - t0) * 1000)
        self.calls.append({"call_id": call_id, "name": name, "arguments": arguments, "result": result[:600], "ms": ms})
        try:
            preview = json.loads(result)
        except Exception:
            preview = {"text": result[:400]}
        ok = not (isinstance(preview, dict) and preview.get("error"))
        if ok:  # a failure is retried for real, not replayed from the cache
            self._recent[key] = (time.monotonic(), result)
        await self.emit("tool.finished", {"call_id": call_id, "name": name, "ms": ms, "ok": ok, "result": _trim(preview)})
        return result

    # ------------------------------------------------------------------ #
    async def tool_calculate(self, a: dict[str, Any], call_id: str) -> str:
        expr = str(a.get("expression", ""))
        try:
            val = safe_eval(expr)
            if isinstance(val, float):
                val = int(val) if val.is_integer() else round(val, 6)
            return json.dumps({"expression": expr, "result": val})
        except Exception as exc:
            return json.dumps({"expression": expr, "error": str(exc)[:120]})

    async def tool_get_weather(self, a: dict[str, Any], call_id: str) -> str:
        # Open-Meteo occasionally times out; two quick retries keep the demo smooth.
        last = ""
        for attempt in range(3):
            last = await _open_meteo_weather(a)
            if "weather_unavailable" not in last:
                return last
            await asyncio.sleep(0.5)
        return last

    async def _bocha(self, query: str, *, freshness: str = "noLimit", count: int = 6) -> dict[str, Any]:
        key = self.cfg.bocha_key()
        if not key:
            return {"error": "search_unavailable:no_bocha_key", "hint": "web search is not configured on this server (BOCHA_API_KEY or secrets/bocha.key); tell the user it is unavailable", "query": query}
        body = {"query": query, "freshness": freshness if freshness in _FRESHNESS else "noLimit", "summary": True, "count": max(1, min(count, 10))}
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(BOCHA_URL, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}, json=body)
        if r.status_code != 200:
            return {"error": f"search_http_{r.status_code}", "query": query}
        d = r.json()
        if d.get("code") not in (200, "200", None) and d.get("msg"):
            return {"error": f"search_error:{d.get('msg')}", "query": query}
        pages = ((d.get("data") or {}).get("webPages") or {}).get("value") or []
        results = []
        for p in pages:
            results.append(
                {
                    "title": _clean(p.get("name")),
                    "site": p.get("siteName") or _domain(p.get("url")),
                    "url": p.get("url"),
                    "published": (p.get("datePublished") or p.get("dateLastCrawled") or "")[:16],
                    "summary": _clean(p.get("summary") or p.get("snippet") or "")[:420],
                }
            )
        return {"query": query, "freshness": body["freshness"], "results": results}

    async def tool_web_search(self, a: dict[str, Any], call_id: str) -> str:
        query = str(a.get("query", "")).strip()
        if not query:
            return json.dumps({"error": "missing query"})
        out = await self._bocha(query, freshness=str(a.get("freshness") or "noLimit"), count=6)
        return _fit_json(out, 3200)

    async def tool_get_news(self, a: dict[str, Any], call_id: str) -> str:
        topic = str(a.get("topic", "")).strip() or "top news"
        period = str(a.get("period") or "oneDay")
        q = topic if any(w in topic.lower() for w in ("news", "新闻", "headline")) else f"{topic} 最新新闻" if _is_cjk(topic) else f"{topic} latest news"
        out = await self._bocha(q, freshness=period if period in ("oneDay", "oneWeek") else "oneDay", count=8)
        if "results" in out:
            out["results"].sort(key=lambda x: x.get("published") or "", reverse=True)
            out["results"] = out["results"][:6]
            out["headlines"] = [{"headline": r["title"], "source": r["site"], "published": r["published"]} for r in out["results"]]
        return _fit_json(out, 3200)


def _fit_json(obj: dict[str, Any], limit: int) -> str:
    """Serialise, shrinking summaries and dropping trailing results until it fits
    (a sliced JSON string would be invalid for the model)."""
    s = json.dumps(obj, ensure_ascii=False)
    cut = 420
    while len(s) > limit and cut > 80:
        cut -= 60
        for r in obj.get("results") or []:
            if isinstance(r, dict) and isinstance(r.get("summary"), str):
                r["summary"] = r["summary"][:cut]
        s = json.dumps(obj, ensure_ascii=False)
    while len(s) > limit and len(obj.get("results") or []) > 1:
        obj["results"].pop()
        if "headlines" in obj:
            obj["headlines"] = obj["headlines"][: len(obj["results"])]
        s = json.dumps(obj, ensure_ascii=False)
    return s


def _trim(x: Any, depth: int = 0) -> Any:
    if isinstance(x, dict):
        return {k: _trim(v, depth + 1) for k, v in list(x.items())[:12]}
    if isinstance(x, list):
        return [_trim(v, depth + 1) for v in x[:6]]
    if isinstance(x, str):
        return x[:240]
    return x


def _clean(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _domain(url: Any) -> str:
    m = re.match(r"https?://([^/]+)", str(url or ""))
    return m.group(1) if m else ""


def _is_cjk(s: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in s)
