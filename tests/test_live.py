"""Live plumbing that runs without a speech API: the input resampler and one scenario run
against a silent socket."""

from __future__ import annotations

import array
import asyncio

from duplexagent.live.config import LiveConfig
from duplexagent.live.instances import LiveFrontend


def resampled(sizes: list[int]) -> bytes:
    fe = LiveFrontend(LiveConfig(frontend="gemini"))
    pcm = array.array("h", [(i * 37) % 2000 - 1000 for i in range(sum(sizes))])
    out, pos = b"", 0
    for n in sizes:
        out += fe._resample(pcm[pos : pos + n].tobytes())
        pos += n
    return out


def test_resampler_output_does_not_depend_on_chunk_sizes(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    whole = resampled([3000])
    assert len(whole) == 2000 * 2  # 24 kHz -> 16 kHz
    assert resampled([1000, 7, 1, 992, 1000]) == whole
    assert resampled([1920] * 3)[: len(resampled([1920]))] == resampled([1920])


class SilentSocket:
    def __init__(self) -> None:
        self.closed = asyncio.Event()

    async def send(self, text: str) -> None:
        pass

    async def close(self) -> None:
        self.closed.set()

    def __aiter__(self):
        return self

    async def __anext__(self):
        await self.closed.wait()
        raise StopAsyncIteration


async def test_a_live_scenario_runs_to_its_report(monkeypatch):
    from duplexagent.backends.mock import MockBackend
    from duplexagent.core.clock import RealClock
    from duplexagent.harness import DEFAULT_GENOME, load_harness
    from duplexagent.live import scenario_runner
    from duplexagent.live.product import _sc
    from duplexagent.sim.tts import SilenceTTS

    monkeypatch.setenv("DUPLEXAGENT_DECISION_URL", "")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "k")

    class Offline(LiveFrontend):
        async def connect(self) -> None:
            self._ws = SilentSocket()

    monkeypatch.setattr(scenario_runner, "make_frontend", lambda cfg, clock: Offline(cfg, clock))
    cfg = LiveConfig(frontend="qwen")
    cfg.max_after_audio_ms = 0
    sc = _sc("hello_en", "direct", "en", [(0, "hi", "delegate", "spawn_task")], dynamics=["single"])
    run = await scenario_runner.run_scenario_live(sc, cfg, load_harness(DEFAULT_GENOME), tts=SilenceTTS(), backend_factory=lambda _sc: MockBackend(RealClock()))
    assert run.error == "timeout" and run.timing["audio_deltas"] == 0 and "agent_audio" in run.timing
