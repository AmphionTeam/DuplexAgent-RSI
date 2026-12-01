"""Tool environment of the demo: the shared executor plus a bilingual weather tool.

``get_weather`` here geocodes in the caller's script, resolves ``day`` (today / tomorrow /
day after tomorrow / weekday / ISO date, in English or Chinese) against the city's local
calendar, and returns that specific day labelled. The shared skill (``backends/skills.get_weather``,
used by ``env_tools.py``) has no ``day`` argument.

``DEMO_ENV_TOOLS`` are offered to the speech model itself: it calls them directly and the
session answers in place (``session.py: _run_env_call``), without a worker task.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
from typing import Any

import httpx

from duplexagent.demo_qwen.env_tools import DemoToolExecutor

# Only facts the speech model can fill from the utterance and read straight back.
# Search and news stay worker skills via spawn_task: the worker has to read the hits.
DEMO_ENV_TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_weather",
        "description": (
            "某个城市某一天的天气预报。用户问天气并说了城市时，直接调用它，不要用 spawn_task；没说城市就先问，不要猜。"
            " / Weather forecast for one city on one day. When the user asks about the weather and names the city, call this"
            " yourself instead of spawn_task. If no city was named, ask for it; do not guess."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "city": {"type": "string", "description": "城市名，照用户的说法 / city name as the user said it, e.g. 深圳 or Shenzhen"},
                "day": {"type": "string", "description": "今天 | 明天 | 后天 | 周一…周日 | YYYY-MM-DD / today | tomorrow | day after tomorrow | Monday…Sunday | YYYY-MM-DD; default today"},
            },
            "required": ["city"],
        },
    },
]
DEMO_ENV_TOOL_NAMES = {t["name"] for t in DEMO_ENV_TOOLS}


def env_tools_openai() -> list[dict[str, Any]]:
    """Chat-completions tool schemas (argument coercion on forced frontend calls)."""
    return [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["parameters"]}} for t in DEMO_ENV_TOOLS]


_CJK = re.compile(r"[\u4e00-\u9fff]")
_WMO = {
    0: ("clear sky", "晴"), 1: ("mainly clear", "大部晴朗"), 2: ("partly cloudy", "局部多云"), 3: ("overcast", "阴"),
    45: ("fog", "雾"), 48: ("rime fog", "雾"), 51: ("light drizzle", "小雨"), 53: ("drizzle", "小雨"), 55: ("dense drizzle", "毛毛雨"),
    61: ("light rain", "小雨"), 63: ("rain", "中雨"), 65: ("heavy rain", "大雨"), 66: ("freezing rain", "冻雨"), 67: ("freezing rain", "冻雨"),
    71: ("light snow", "小雪"), 73: ("snow", "中雪"), 75: ("heavy snow", "大雪"), 77: ("snow grains", "雪"),
    80: ("rain showers", "阵雨"), 81: ("rain showers", "阵雨"), 82: ("violent rain showers", "强阵雨"),
    85: ("snow showers", "阵雪"), 86: ("snow showers", "阵雪"), 95: ("thunderstorm", "雷阵雨"), 96: ("thunderstorm with hail", "雷阵雨伴冰雹"), 99: ("thunderstorm with hail", "雷阵雨伴冰雹"),
}
_DAY_WORDS = {"today": 0, "今天": 0, "今日": 0, "tonight": 0, "今晚": 0, "tomorrow": 1, "明天": 1, "明日": 1, "day after tomorrow": 2, "后天": 2, "後天": 2}
_WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6, "周一": 0, "周二": 1, "周三": 2, "周四": 3, "周五": 4, "周六": 5, "周日": 6, "周天": 6, "星期一": 0, "星期二": 1, "星期三": 2, "星期四": 3, "星期五": 4, "星期六": 5, "星期日": 6, "星期天": 6}


def _resolve_day(day: str, today: dt.date) -> tuple[int, str]:
    """(offset in days from the city's today, label) for the worker's ``day`` argument."""
    d = (day or "today").strip().lower()
    if d in _DAY_WORDS:
        return _DAY_WORDS[d], d
    if d in _WEEKDAYS:
        off = (_WEEKDAYS[d] - today.weekday()) % 7
        return off, d
    try:
        target = dt.date.fromisoformat(d[:10])
        return (target - today).days, d
    except ValueError:
        return 0, "today"


_GEO_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


class QwenDemoTools(DemoToolExecutor):
    """The shared executor (calculate, web_search, get_news) with the bilingual ``get_weather``."""

    async def tool_get_weather(self, a: dict[str, Any], call_id: str) -> str:
        city = str(a.get("city", "")).strip()
        if not city:
            return json.dumps({"error": "missing city"})
        lang = "zh" if _CJK.search(city) else "en"
        last: dict[str, Any] = {}
        for attempt in range(3):
            try:
                return json.dumps(await self._weather(city, str(a.get("day") or "today"), lang), ensure_ascii=False)[:1500]
            except _CityUnknown as exc:
                last = {"error": f"unknown city {city}", "hint": str(exc)}
                break
            except Exception as exc:  # Open-Meteo occasionally times out
                last = {"error": f"weather_unavailable:{type(exc).__name__}"}
                await asyncio.sleep(0.5)
        return json.dumps(last, ensure_ascii=False)

    async def _weather(self, city: str, day: str, lang: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=10) as client:
            g = _GEO_CACHE.get((city.lower(), lang))
            if g is None:
                geo = await client.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": city, "count": 1, "language": lang})
                g = (geo.json().get("results") or [None])[0]
                if not g and lang == "zh":  # a romanised or English name typed in a Chinese sentence
                    geo = await client.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": city, "count": 1, "language": "en"})
                    g = (geo.json().get("results") or [None])[0]
                if not g:
                    raise _CityUnknown("try the city's English name")
                _GEO_CACHE[(city.lower(), lang)] = g  # geocoding round trips can take several seconds
            wx = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": g["latitude"],
                    "longitude": g["longitude"],
                    "timezone": g.get("timezone") or "auto",
                    "forecast_days": 7,
                    "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum,wind_speed_10m_max,sunrise,sunset",
                },
            )
            data = wx.json()
        daily = data.get("daily") or {}
        dates = daily.get("time") or []
        cur = data.get("current") or {}
        local_today = dt.date.fromisoformat(str(cur.get("time") or dates[0])[:10])
        off, label = _resolve_day(day, local_today)
        if not 0 <= off < len(dates):
            off, label = 0, "today"
        code = (daily.get("weather_code") or [None] * 7)[off]
        desc = _WMO.get(int(code), ("", ""))[0 if lang == "en" else 1] if code is not None else ""
        out: dict[str, Any] = {
            "city": g["name"],
            "region": g.get("admin1"),
            "country": g.get("country"),
            "local_time": cur.get("time"),
            "requested_day": label,
            "date": dates[off],
            "forecast": {
                "condition": desc,
                "temp_max_c": (daily.get("temperature_2m_max") or [None] * 7)[off],
                "temp_min_c": (daily.get("temperature_2m_min") or [None] * 7)[off],
                "precipitation_probability_pct": (daily.get("precipitation_probability_max") or [None] * 7)[off],
                "precipitation_mm": (daily.get("precipitation_sum") or [None] * 7)[off],
                "wind_max_kmh": (daily.get("wind_speed_10m_max") or [None] * 7)[off],
            },
        }
        if off == 0:
            cc = cur.get("weather_code")
            out["now"] = {
                "condition": _WMO.get(int(cc), ("", ""))[0 if lang == "en" else 1] if cc is not None else "",
                "temp_c": cur.get("temperature_2m"),
                "feels_like_c": cur.get("apparent_temperature"),
                "humidity_pct": cur.get("relative_humidity_2m"),
                "wind_kmh": cur.get("wind_speed_10m"),
            }
        out["note"] = "this is the forecast for requested_day only; ask again with another day if needed"
        return out


class _CityUnknown(Exception):
    pass


__all__ = ["QwenDemoTools", "DEMO_ENV_TOOLS", "DEMO_ENV_TOOL_NAMES", "env_tools_openai"]
