"""The live frontend (any provider in ``frontends/providers.py``) and the OpenRouter worker."""

from __future__ import annotations

import array
import json
import math
from typing import Any, Iterable

from duplexagent.backends.openai_compat import OpenAICompatBackend
from duplexagent.backends.skills import execute_tool
from duplexagent.core.clock import Clock
from duplexagent.core.events import FrontendCommand, FrontendEvent, HandoffSignal
from duplexagent.frontends.providers import realtime_args
from duplexagent.frontends.realtime import RealtimeFrontend
from duplexagent.harness.textutil import to_ascii
from duplexagent.live.config import LiveConfig


class _BenchToolsFrontend(RealtimeFrontend):
    def _init_bench_tools(self, bench_tools: Iterable[dict[str, Any]]) -> None:
        tools = [dict(t) for t in bench_tools]
        if self.capabilities.ascii_only:
            tools = json.loads(to_ascii(json.dumps(tools, ensure_ascii=False)))
        self.bench_tools = tools
        self.bench_tool_names = {t["name"] for t in self.bench_tools}
        self.n_normalised = 0

    async def _apply_configure(self, cmd: FrontendCommand) -> None:
        if self.bench_tools:
            have = {t.get("name") for t in cmd.tools}
            cmd = cmd.model_copy(update={"tools": list(cmd.tools) + [t for t in self.bench_tools if t["name"] not in have]})
        await super()._apply_configure(cmd)

    def translate(self, ev: dict[str, Any], t_ms: int) -> list[FrontendEvent]:
        out = super().translate(ev, t_ms)
        if not self.bench_tool_names:
            return out
        for i, e in enumerate(out):
            if e.type == "agent_handoff" and e.handoff is not None and e.handoff.name in self.bench_tool_names:
                h = e.handoff
                self.n_normalised += 1
                sig = HandoffSignal(call_id=h.call_id, name="spawn_task", arguments={}, channel=h.channel, raw={**h.raw, "frontend_tool": h.name, "frontend_arguments": h.arguments, "normalised": True})
                out[i] = FrontendEvent(type="agent_handoff", t_ms=e.t_ms, handoff=sig)
        return out


class LiveFrontend(_BenchToolsFrontend):
    """The provider's adapter on the exam clock: user audio arrives at ``cfg.audio_rate`` and is
    resampled to the provider's input rate."""

    def __init__(self, cfg: LiveConfig, clock: Clock | None = None, *, bench_tools: Iterable[dict[str, Any]] = ()) -> None:
        prov = cfg.provider()
        super().__init__(**realtime_args(cfg.frontend, clock=clock, audio_rate=prov.in_rate))
        self._in_rate = cfg.audio_rate
        self._out_rate = prov.in_rate
        self._rs_last = 0.0
        self._rs_phase = 0.0
        self._init_bench_tools(bench_tools)

    def _resample(self, pcm16: bytes) -> bytes:
        if self._in_rate == self._out_rate or len(pcm16) < 2:
            return pcm16
        samples = array.array("h")
        samples.frombytes(pcm16[: len(pcm16) - len(pcm16) % 2])
        if not samples:
            return b""
        src = [self._rs_last, *[float(s) for s in samples]]
        step = self._in_rate / self._out_rate
        # every position before len(samples); the carried phase stays in [0, step)
        n_out = math.ceil((len(samples) - self._rs_phase) / step)
        if n_out <= 0:
            self._rs_phase -= len(samples)
            self._rs_last = float(samples[-1])
            return b""
        out = array.array("h")
        pos = self._rs_phase
        last = len(src) - 1
        for _ in range(n_out):
            i = min(int(pos), last - 1)
            frac = pos - int(pos)
            y = src[i] + (src[i + 1] - src[i]) * frac
            out.append(max(-32768, min(32767, int(y))))
            pos += step
        self._rs_phase = pos - len(samples)
        self._rs_last = float(samples[-1])
        return out.tobytes()

    async def send_audio(self, pcm16: bytes) -> None:
        out = self._resample(pcm16)
        if out:
            await super().send_audio(out)


def live_capabilities(cfg: LiveConfig | None = None):
    return (cfg or LiveConfig()).provider().capabilities


def make_frontend(cfg: LiveConfig, clock: Clock | None = None, *, bench_tools: Iterable[dict[str, Any]] = ()) -> _BenchToolsFrontend:
    prov = cfg.provider()
    if not prov.api_key():
        env = " or ".join(prov.key_env)
        raise RuntimeError(f"{prov.label} needs {env} or secrets/{prov.key_file}")
    return LiveFrontend(cfg, clock, bench_tools=bench_tools)


class RecordingToolExecutor:
    def __init__(self, bench_tool_names: Iterable[str]) -> None:
        self.names = set(bench_tool_names)
        self.calls: list[dict[str, Any]] = []
        self._seen: set[tuple[str, str]] = set()

    async def __call__(self, name: str, arguments: dict[str, Any]) -> str:
        if name in self.names:
            key = (name, json.dumps(arguments, sort_keys=True, ensure_ascii=False))
            if key in self._seen:
                return json.dumps({"status": "duplicate", "note": "This exact call was already executed; do not repeat it. Answer the user now."})
            self._seen.add(key)
            self.calls.append({"name": name, "arguments": arguments})
            return json.dumps({"status": "ok", "note": f"{name} was executed. This environment returns no result values: do not call it again."})
        return await execute_tool(name, arguments)


def make_backend(cfg: LiveConfig, *, executor: RecordingToolExecutor | None = None) -> OpenAICompatBackend:
    if not cfg.api_key():
        raise RuntimeError(f"worker needs DUPLEXAGENT_BACKEND_API_KEY or OPENROUTER_API_KEY or {cfg.key_file}")
    return OpenAICompatBackend(
        base_url=cfg.backend_base_url,
        api_key=cfg.api_key(),
        model=cfg.backend_model,
        key_file=str(cfg.key_file),
        tool_executor=executor,
        extra_headers={"HTTP-Referer": "https://github.com/duplexagent", "X-Title": "DuplexAgent"},
        retries=1,
    )
