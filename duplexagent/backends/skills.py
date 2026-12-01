"""Tool executors for backend skills. Deterministic where possible; network
tools degrade to an explicit error string so the backend can say so."""

from __future__ import annotations

import ast
import asyncio
import json
import math
import operator
import os
import re
from typing import Any

import httpx

from duplexagent.backends.providers import PROVIDERS, resolve_provider

_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
    ast.Mod: operator.mod,
    ast.FloorDiv: operator.floordiv,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}
_FUNCS = {"sqrt": math.sqrt, "abs": abs, "round": round, "log": math.log, "exp": math.exp, "sin": math.sin, "cos": math.cos, "tan": math.tan, "pi": math.pi, "e": math.e}


def safe_eval(expr: str) -> float:
    node = ast.parse(expr.replace("^", "**"), mode="eval").body

    def ev(n: ast.AST) -> Any:
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        if isinstance(n, ast.Name) and n.id in _FUNCS and not callable(_FUNCS[n.id]):
            return _FUNCS[n.id]
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in _FUNCS:
            return _FUNCS[n.func.id](*[ev(a) for a in n.args])
        raise ValueError(f"unsupported expression element: {type(n).__name__}")

    return ev(node)


async def calculate(arguments: dict[str, Any]) -> str:
    expr = str(arguments.get("expression", ""))
    try:
        val = safe_eval(expr)
        if isinstance(val, float) and val.is_integer():
            val = int(val)
        return json.dumps({"expression": expr, "result": val})
    except Exception as exc:
        return json.dumps({"expression": expr, "error": str(exc)[:120]})


_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_GEO_CACHE: dict[str, dict[str, Any] | None] = {}


async def _geocode(client: httpx.AsyncClient, city: str) -> dict[str, Any] | None:
    """Run Open-Meteo geocoding in the city name's own script (non-Latin names may miss the English index)."""
    if city.lower() in _GEO_CACHE:
        return _GEO_CACHE[city.lower()]
    g = None
    for lang in (("zh", "en") if _CJK.search(city) else ("en",)):
        r = await client.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": city, "count": 1, "language": lang})
        g = (r.json().get("results") or [None])[0]
        if g:
            break
    _GEO_CACHE[city.lower()] = g
    return g


async def _open_meteo(client: httpx.AsyncClient, g: dict[str, Any]) -> dict[str, Any]:
    wx = await client.get(
        "https://api.open-meteo.com/v1/forecast",
        params={"latitude": g["latitude"], "longitude": g["longitude"], "current": "temperature_2m,weather_code", "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max", "forecast_days": 3, "timezone": "auto"},
    )
    d = wx.json()
    return {**d.get("current", {}), "daily": d.get("daily", {}), "via": "open-meteo"}


async def _wttr(client: httpx.AsyncClient, where: str) -> dict[str, Any]:
    r = await client.get(f"https://wttr.in/{where}", params={"format": "j1"})
    d = r.json()
    cur = (d.get("current_condition") or [{}])[0]
    days = [
        {
            "date": w.get("date"),
            "max_c": w.get("maxtempC"),
            "min_c": w.get("mintempC"),
            "rain_chance_pct": max((int(h.get("chanceofrain") or 0) for h in w.get("hourly") or []), default=None),
            "condition": ((w.get("hourly") or [{}])[len(w.get("hourly") or [{}]) // 2].get("weatherDesc") or [{}])[0].get("value"),
        }
        for w in d.get("weather") or []
    ]
    area = (d.get("nearest_area") or [{}])[0]
    return {
        "area": ((area.get("areaName") or [{}])[0]).get("value"),
        "temp_c": cur.get("temp_C"),
        "condition": ((cur.get("weatherDesc") or [{}])[0]).get("value"),
        "daily": days,
        "via": "wttr.in",
    }


async def get_weather(arguments: dict[str, Any]) -> str:
    """Open-Meteo and wttr.in raced; the first good answer wins (either host can stall for 10 s+)."""
    city = str(arguments.get("city", "")).strip()
    if not city:
        return json.dumps({"error": "missing city"})
    errors: list[str] = []
    g: dict[str, Any] | None = None
    async with httpx.AsyncClient(timeout=6) as client:
        try:
            g = await _geocode(client, city)
        except Exception as exc:
            errors.append(f"geocode:{type(exc).__name__}")
        head = {"city": g["name"], "region": g.get("admin1"), "country": g.get("country")} if g else {"city": city}
        where = f"{g['latitude']:.3f},{g['longitude']:.3f}" if g else city
        sources = {asyncio.ensure_future(_wttr(client, where)): "wttr"}
        if g:
            sources[asyncio.ensure_future(_open_meteo(client, g))] = "open-meteo"
        pending = set(sources)
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    if t.exception() is None:
                        return json.dumps({**head, **t.result()}, ensure_ascii=False)[:1500]
                    errors.append(f"{sources[t]}:{type(t.exception()).__name__}")
        finally:
            for t in pending:
                t.cancel()
    if not g and not any(e.startswith("geocode") for e in errors):
        return json.dumps({"error": f"unknown city {city}", "hint": "try the English name"}, ensure_ascii=False)
    return json.dumps({"error": "weather_unavailable:" + ",".join(errors)}, ensure_ascii=False)


async def web_search(arguments: dict[str, Any]) -> str:
    """Tavily when ``TAVILY_API_KEY`` is set; otherwise a search-grounded model on OpenRouter
    (``DUPLEXAGENT_SEARCH_MODEL``, default ``perplexity/sonar``, about half a cent a search)."""
    query = str(arguments.get("query", "")).strip()
    if not query:
        return json.dumps({"error": "missing query"})
    key = os.environ.get("TAVILY_API_KEY")
    if not key:
        return await _search_openrouter(query)
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post("https://api.tavily.com/search", json={"api_key": key, "query": query, "max_results": 5, "include_answer": True})
            d = r.json()
            return json.dumps({"answer": d.get("answer"), "results": [{"title": x.get("title"), "url": x.get("url"), "content": (x.get("content") or "")[:300]} for x in d.get("results", [])]})[:2500]
    except Exception as exc:
        return json.dumps({"error": f"search_unavailable:{type(exc).__name__}", "query": query})


def _openrouter_key() -> str:
    """``OPENROUTER_API_KEY``, else the backend's key when the backend is OpenRouter itself:
    ``DUPLEXAGENT_BACKEND_API_KEY`` may belong to another vendor and must not be sent here."""
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if key:
        return key
    try:
        backend_url = resolve_provider().base_url
    except ValueError:
        return ""
    return os.environ.get("DUPLEXAGENT_BACKEND_API_KEY", "").strip() if backend_url == PROVIDERS["openrouter"].base_url else ""


async def _search_openrouter(query: str) -> str:
    key = _openrouter_key()
    if not key.strip():
        return json.dumps({"error": "search_unavailable:no_api_key (TAVILY_API_KEY or OPENROUTER_API_KEY)", "query": query})
    model = os.environ.get("DUPLEXAGENT_SEARCH_MODEL", "").strip() or "perplexity/sonar"
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": "Search the web and answer in at most 120 words, with the facts and dates that matter. Answer in the language of the query."},
            {"role": "user", "content": query},
        ],
        "max_tokens": 400,
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post("https://openrouter.ai/api/v1/chat/completions", headers={"Authorization": f"Bearer {key.strip()}"}, json=body)
        if r.status_code != 200:
            return json.dumps({"error": f"search_unavailable:http_{r.status_code}", "query": query})
        d = r.json()
        msg = (d.get("choices") or [{}])[0].get("message") or {}
        cites = [a.get("url_citation", {}) for a in msg.get("annotations") or [] if isinstance(a, dict)]
        results = [{"title": c.get("title"), "url": c.get("url")} for c in cites if c.get("url")][:5] or [{"url": u} for u in (d.get("citations") or [])[:5]]
        return json.dumps({"answer": msg.get("content"), "results": results, "via": model}, ensure_ascii=False)[:2500]
    except Exception as exc:
        return json.dumps({"error": f"search_unavailable:{type(exc).__name__}", "query": query})


TOOLS = {"calculate": calculate, "get_weather": get_weather, "web_search": web_search}


async def execute_tool(name: str, arguments: dict[str, Any]) -> str:
    fn = TOOLS.get(name)
    if fn is None:
        return json.dumps({"error": f"unknown tool {name}"})
    return await fn(arguments)
