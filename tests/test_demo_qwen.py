"""Browser demo: session renewal, key redaction, tool cache and the HTTP surface. No network."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from types import SimpleNamespace
from typing import Any

import pytest

fastapi = pytest.importorskip("fastapi")

from duplexagent.demo_qwen import server as demo_server  # noqa: E402
from duplexagent.demo_qwen import session as demo_session  # noqa: E402
from duplexagent.demo_qwen.config import DemoQwenConfig  # noqa: E402
from duplexagent.demo_qwen.env_tools import DemoToolExecutor  # noqa: E402
from duplexagent.demo_qwen.tools import DEMO_ENV_TOOLS, _resolve_day  # noqa: E402

SPEECH_KEY = "sk-speech-test-0123456789"
BACKEND_KEY = "sk-backend-test-0123456789"
BOCHA_KEY = "sk-bocha-test-0123456789"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    monkeypatch.setenv("DUPLEXAGENT_FRONTEND", "qwen")
    monkeypatch.delenv("DUPLEXAGENT_LIVE_FRONTEND", raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY", SPEECH_KEY)
    monkeypatch.setenv("DUPLEXAGENT_BACKEND_API_KEY", BACKEND_KEY)
    monkeypatch.setenv("BOCHA_API_KEY", BOCHA_KEY)
    monkeypatch.setenv("DUPLEXAGENT_QDEMO_TRACES", str(tmp_path / "traces"))
    monkeypatch.setenv("DUPLEXAGENT_QDEMO_WORKSPACE", str(tmp_path / "workspaces"))
    monkeypatch.delenv("DUPLEXAGENT_AGENT", raising=False)
    return tmp_path


# --------------------------------------------------------------------------- redaction
def test_redact_masks_configured_keys_and_url_params(env: Any) -> None:
    cfg = DemoQwenConfig()
    text = f"InvalidURI: wss://h/ws?key=abc123&model=m isn't valid | Bearer {SPEECH_KEY} | {BACKEND_KEY} | {BOCHA_KEY}"
    out = cfg.redact(text)
    for secret in ("abc123", SPEECH_KEY, BACKEND_KEY, BOCHA_KEY):
        assert secret not in out
    assert "key=***&model=m" in out


def test_missing_speech_key_hint_names_the_variable(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHSCOPE_API_KEY", "")
    monkeypatch.setenv("DUPLEXAGENT_QWEN_KEY_FILE", str(env / "missing.key"))
    probe = asyncio.run(demo_server._probe_frontend(DemoQwenConfig()))
    assert probe["ok"] is False and probe["key_present"] is False
    assert "DASHSCOPE_API_KEY" in probe["error"]


# --------------------------------------------------------------------------- HTTP surface
def test_config_and_health_expose_no_keys(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    async def fake_probe(cfg: DemoQwenConfig) -> dict[str, Any]:
        return {"ok": True, "name": "qwen", "url": cfg.speech_url(), "model": cfg.realtime_model, "key_present": True, "ms": 1}

    monkeypatch.setattr(demo_server, "_probe_frontend", fake_probe)
    client = TestClient(demo_server.create_app(DemoQwenConfig()))
    for path in ("/api/config", "/api/health"):
        r = client.get(path)
        assert r.status_code == 200
        for secret in (SPEECH_KEY, BACKEND_KEY, BOCHA_KEY):
            assert secret not in r.text
    health = client.get("/api/health").json()
    assert health["backend_key"] is True and health["bocha_key"] is True
    cfg = client.get("/api/config").json()
    assert cfg["frontend"]["in_rate"] == 16000 and cfg["frontend"]["out_rate"] == 24000


# --------------------------------------------------------------------------- bridge lifecycle
class FakeSession:
    instances: list["FakeSession"] = []
    fail_start: set[int] = set()
    on_start: Any = None

    def __init__(self, cfg: Any, harness: Any, *, send: Any, send_audio: Any, greet: bool, memory: Any, generation: int) -> None:
        self.generation = generation
        self.id = f"s{generation}"
        self.on_closed: Any = None
        self.companion = False
        self.closed = False
        self._closing = False
        self.text: list[str] = []
        self.fail_text = False
        self.frontend = SimpleNamespace(connected=True, _user_speaking=False)
        self.clock = SimpleNamespace(now_ms=lambda: 0)
        memory = memory or SimpleNamespace(turns=[], reset_recovery_text=lambda: "")
        self.session = SimpleNamespace(memory=memory, ledger=SimpleNamespace(active_tasks=lambda: []))
        FakeSession.instances.append(self)

    async def start(self) -> None:
        if FakeSession.on_start is not None:
            FakeSession.on_start(self)
        if self.generation in FakeSession.fail_start:
            raise ConnectionError("handshake failed")

    async def close(self) -> None:
        self.closed = True

    async def inject_recovery(self, text: str) -> None:
        return None

    async def text_in(self, text: str) -> None:
        if self.fail_text:
            raise ConnectionError("socket gone")
        self.text.append(text)


@pytest.fixture
def bridge(env: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    FakeSession.instances = []
    FakeSession.fail_start = set()
    FakeSession.on_start = None
    monkeypatch.setattr(demo_session, "QwenDemoSession", FakeSession)
    cfg = DemoQwenConfig()
    cfg.renew_min_interval_s = 0.0
    sent: list[dict[str, Any]] = []

    async def send(obj: dict[str, Any]) -> None:
        sent.append(obj)

    async def send_audio(pcm: bytes) -> None:
        return None

    b = demo_session.QwenDemoBridge(cfg, harness=None, send=send, send_audio=send_audio)  # type: ignore[arg-type]
    b.sent = sent
    return b


async def test_idle_timeout_renews_while_the_socket_is_still_open(bridge: Any) -> None:
    await bridge.start()
    first = bridge.sess
    assert first.frontend.connected
    await first.on_closed("idle_timeout")
    assert bridge.sess is not first and first.closed
    assert any(m.get("type") == "session.renewed" for m in bridge.sent)
    # a late close notification of the replaced session must not renew the new one
    second = bridge.sess
    await first.on_closed("closed_by_server")
    assert bridge.sess is second and len(FakeSession.instances) == 2
    await bridge.close()


async def test_failed_start_closes_the_half_open_session(bridge: Any) -> None:
    FakeSession.fail_start = {1}
    with pytest.raises(ConnectionError):
        await bridge.start()
    assert FakeSession.instances[0].closed
    await bridge.close()


async def test_text_is_not_retried_on_the_same_dead_session(bridge: Any) -> None:
    await bridge.start()
    first = bridge.sess
    first.fail_text = True
    FakeSession.fail_start = {2}
    await bridge.text_in("hello")  # the renewal fails; this must not raise into the websocket loop
    assert bridge.sess is first
    assert any(m.get("type") == "session.error" for m in bridge.sent)
    await bridge.close()


async def test_renewal_finishing_after_close_does_not_leak(bridge: Any) -> None:
    await bridge.start()
    FakeSession.on_start = lambda s: setattr(bridge, "_closing", True) if s.generation == 2 else None
    await bridge.renew("requested", force=True)
    new = FakeSession.instances[-1]
    assert new.generation == 2 and new.closed
    await bridge.close()


# --------------------------------------------------------------------------- tools
async def test_tool_errors_are_not_replayed_from_the_cache() -> None:
    events: list[str] = []

    async def emit(kind: str, data: dict[str, Any]) -> None:
        events.append(kind)

    tools = DemoToolExecutor(SimpleNamespace(bocha_key=lambda: ""), emit=emit)
    bad = {"expression": "(1 + 2 + 3 + 4 + 5 + 6 + 7 + 8 + 9 + 10 + 11 + 12) / 0"}
    assert "error" in json.loads(await tools("calculate", bad))
    await tools("calculate", bad)
    assert "tool.deduped" not in events
    await tools("calculate", {"expression": "17 * 23 + 89"})
    again = json.loads(await tools("calculate", {"expression": "17 * 23 + 89"}))
    assert again["result"] == 480 and events.count("tool.deduped") == 1


async def test_search_without_key_explains_itself() -> None:
    tools = DemoToolExecutor(SimpleNamespace(bocha_key=lambda: ""))
    out = json.loads(await tools("web_search", {"query": "x"}))
    assert out["error"] == "search_unavailable:no_bocha_key" and "BOCHA_API_KEY" in out["hint"]


def test_weather_tool_prompt_is_bilingual_and_days_resolve() -> None:
    (weather,) = DEMO_ENV_TOOLS
    assert "spawn_task" in weather["description"] and "天气" in weather["description"]
    monday = dt.date(2026, 11, 30)
    assert _resolve_day("day after tomorrow", monday) == (2, "day after tomorrow")
    assert _resolve_day("周天", monday)[0] == 6
    assert _resolve_day("Monday", monday)[0] == 0
    assert _resolve_day("2026-12-03", monday)[0] == 3
