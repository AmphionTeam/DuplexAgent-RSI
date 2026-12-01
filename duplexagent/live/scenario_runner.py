"""Play a scenario's user audio into the live frontend and score the trace.

The user track is speech from ``duplexagent.sim.tts``. The frontend is any
provider in ``frontends/providers.py``. The worker is the real
OpenRouter backend named by the genome.
"""

from __future__ import annotations

import asyncio
import json
import time
import traceback
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from duplexagent.core.clock import RealClock
from duplexagent.core.session import HarnessSession
from duplexagent.core.trace import TraceLogger
from duplexagent.harness import Harness, load_harness
from duplexagent.live.audio import AudioCapture, RealtimeDriver, SegmentDriver, write_wav
from duplexagent.live.config import LiveConfig
from duplexagent.live.instances import RecordingToolExecutor, make_backend, make_frontend
from duplexagent.sim.scenario import Scenario
from duplexagent.sim.scorer import Outcome, aggregate, score_trace
from duplexagent.sim.tts import RenderedScenario, SilenceTTS, TTSClient, default_tts, render_scenario


@dataclass
class ScenarioRun:
    scenario: Scenario
    outcome: Outcome | None
    trace_path: Path | None
    wav_path: Path | None
    wall_s: float
    timing: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    trace_rows: list[dict[str, Any]] = field(default_factory=list)

    def row(self) -> dict[str, Any]:
        return {"id": self.scenario.scenario_id, "family": self.scenario.family, "dynamics": self.scenario.dynamics, "audio": self.scenario.audio.model_dump(), "error": self.error, "wall_s": round(self.wall_s, 1), **self.timing, **(self.outcome.model_dump() if self.outcome else {})}


async def run_scenario_live(
    sc: Scenario,
    cfg: LiveConfig,
    harness: Harness,
    *,
    tts: TTSClient | SilenceTTS,
    trace_path: Path | None = None,
    wav_path: Path | None = None,
    agent_wav_path: Path | None = None,
    schedule: str = "adaptive",
    log: Callable[[str], None] | None = None,
    backend_factory: Callable[[Scenario], Any] | None = None,
) -> ScenarioRun:
    say = log or (lambda s: None)
    t_wall = time.monotonic()
    rendered: RenderedScenario = render_scenario(sc, tts)
    if wav_path is not None:
        rendered.write(wav_path)
    sc_r = rendered.scenario
    clock = RealClock()
    frontend = make_frontend(cfg, clock)
    backend = backend_factory(sc) if backend_factory is not None else make_backend(cfg, executor=RecordingToolExecutor([]))
    trace = TraceLogger(trace_path, session_id=f"live:{sc.scenario_id}")
    session = HarnessSession(harness, frontend, backend, clock=clock, trace=trace)
    trace.log(0, "sim", "scenario", scenario_id=sc.scenario_id, family=sc.family, dynamics=sc.dynamics, seed=sc.audio.seed, behavior={"kind": f"{cfg.frontend}_live", "frontend": frontend.capabilities.name, "backend": "real"}, expected=sc_r.expected.model_dump(), audio=sc_r.audio.model_dump(), render={"duration_ms": rendered.duration_ms, "turns": [t.__dict__ for t in rendered.turns]})
    timing: dict[str, Any] = {"audio_ms": rendered.duration_ms, "backend": "real", "schedule": schedule, "frontend": cfg.frontend}
    error = ""
    capture = AudioCapture(frontend.audio_out, clock.now_ms, rate=cfg.audio_rate)
    bps = cfg.audio_rate * 2 // 1000
    if schedule == "adaptive":
        tail = rendered.pcm[max(0, len(rendered.pcm) - rendered.tail_ms * bps) :]
        driver: RealtimeDriver = SegmentDriver(frontend.send_audio, rate=cfg.audio_rate, filler=tail)
    else:
        driver = RealtimeDriver(frontend.send_audio, rate=cfg.audio_rate)
    tasks: list[asyncio.Task] = []
    t0 = 0
    anchors: list[dict[str, Any]] = []
    try:
        await session.start()
        ev_task = asyncio.create_task(session.run_forever(), name="live:events")
        cap_task = asyncio.create_task(capture.run(), name="live:capture")
        tasks += [ev_task, cap_task]
        await asyncio.sleep(0.3)
        t0 = clock.now_ms()
        timing["t0_ms"] = t0

        def log_turn(turn: Any, t_ms: int, **extra: Any) -> None:
            trace.log(t_ms, "sim", "user_turn", intent=turn.intent, text=turn.text, expects_handoff=turn.expects_handoff, tool=turn.handoff_tool, duration_ms=turn.duration_ms, source="tts", **extra)

        async def announce() -> None:
            for turn in sc_r.turns:
                delay = (t0 + turn.t_ms - clock.now_ms()) / 1000
                if delay > 0:
                    await asyncio.sleep(delay)
                log_turn(turn, clock.now_ms())

        def _speaking_result() -> bool:
            if not frontend._agent_speaking:
                return False
            if not session.ledger.active_tasks():
                return True
            t_last_out = max((c.t_ms for c in session.commands if c.type in ("handoff_result", "inject_context")), default=-1)
            return t_last_out >= 0 and any(r["stream"] == "frontend" and r["kind"] == "agent_speech_started" and r["t_ms"] >= t_last_out for r in trace.rows)

        async def play_adaptive() -> None:
            assert isinstance(driver, SegmentDriver)
            prev_sched_end = rendered.turns[0].t_ms if rendered.turns else 0
            prev_play_end = t0
            for rt, turn in zip(rendered.turns, sc_r.turns):
                gap = max(rt.t_ms - prev_sched_end, 0)
                target = prev_play_end + gap
                anchor = "gap"
                if turn.intent in ("barge_in", "backchannel"):
                    deadline = target + cfg.anchor_wait_ms
                    anchor = "agent_speaking"
                    while clock.now_ms() < deadline and not _speaking_result():
                        await asyncio.sleep(0.05)
                    if not _speaking_result():
                        anchor = "agent_speaking:timeout"
                    else:
                        await asyncio.sleep(cfg.anchor_offset_ms / 1000)
                else:
                    delay = (target - clock.now_ms()) / 1000
                    if delay > 0:
                        await asyncio.sleep(delay)
                t_play = clock.now_ms()
                seg = rendered.pcm[rt.t_ms * bps : (rt.t_ms + rt.duration_ms) * bps]
                turn.t_ms = t_play
                log_turn(turn, t_play, anchor=anchor, scripted_t_ms=rt.t_ms)
                anchors.append({"turn": rt.index, "intent": turn.intent, "anchor": anchor, "t_ms": t_play, "scripted_t_ms": rt.t_ms})
                await driver.play(seg)
                prev_play_end = clock.now_ms()
                prev_sched_end = rt.t_ms + rt.duration_ms
            driver.finish()

        if schedule == "adaptive":
            tasks.append(asyncio.create_task(play_adaptive(), name="live:turns"))
            tasks.append(asyncio.create_task(driver.run(), name="live:driver"))
        else:
            tasks.append(asyncio.create_task(announce(), name="live:turns"))
            tasks.append(asyncio.create_task(driver.run(rendered.pcm), name="live:driver"))
        await driver.audio_done.wait()
        timing["anchors"] = anchors
        t_audio_end = clock.now_ms()
        timing["t_audio_end_ms"] = t_audio_end
        trace.log(t_audio_end, "live", "audio_end", frames=driver.frames_sent)
        min_after = 4000
        while True:
            await asyncio.sleep(0.2)
            now = clock.now_ms()
            if ev_task.done():
                exc = ev_task.exception() if not ev_task.cancelled() else None
                error = f"event_stream_ended:{type(exc).__name__}:{str(exc)[:120]}" if exc else "event_stream_ended"
                break
            last_activity = max(trace.rows[-1]["t_ms"] if trace.rows else 0, frontend._last_agent_audio_ms)
            busy = bool(session.ledger.active_tasks()) or session._deciding > 0 or any(not t.done() and not t.get_name().startswith("progress") for t in session._bg)
            t_last_out = max((c.t_ms for c in session.commands if c.type in ("handoff_result", "inject_context")), default=-1)
            spoke_since_out = t_last_out >= 0 and any(r["stream"] == "frontend" and r["kind"] == "agent_speech_started" and r["t_ms"] >= t_last_out for r in trace.rows)
            awaiting_reply = t_last_out >= 0 and not spoke_since_out and now - t_last_out < cfg.reply_grace_ms
            awaiting_turn = False
            if cfg.turn_reply_grace_ms > 0:
                t_last_user = max((r["t_ms"] for r in trace.rows if r["stream"] == "frontend" and (r["kind"] == "user_speech_stopped" or (r["kind"] == "user_transcript" and r.get("final")))), default=-1)
                reacted = t_last_user >= 0 and any(r["stream"] == "frontend" and r["kind"] in ("agent_handoff", "agent_handoff_partial", "agent_speech_started") and r["t_ms"] >= t_last_user for r in trace.rows)
                awaiting_turn = t_last_user >= 0 and not reacted and now - t_last_user < cfg.turn_reply_grace_ms
            # the frontend's turn detector may still be on the user's turn long after the audio ended.
            # audio held during session setup is a fixed delay, not a queue that has to empty
            user_open = bool(getattr(frontend, "_user_speaking", False))
            if now - t_audio_end >= min_after and not busy and not frontend._agent_speaking and not user_open and now - last_activity >= cfg.hangover_ms and not awaiting_reply and not awaiting_turn:
                break
            if now - t_audio_end > cfg.max_after_audio_ms:
                error = "timeout"
                trace.log(now, "live", "timeout", active=[r.task_id for r in session.ledger.active_tasks()], speaking=frontend._agent_speaking)
                break
        timing["t_end_ms"] = clock.now_ms()
    except Exception as exc:
        error = f"{type(exc).__name__}:{str(exc)[:200]}"
        trace.log(clock.now_ms(), "live", "error", error=error, tb=traceback.format_exc()[-1500:])
    finally:
        driver.stop()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await session.close()
        except Exception as exc:
            trace.log(clock.now_ms(), "live", "close_error", error=str(exc)[:200])
            trace.close()
    timing.update({"audio_deltas": frontend.n_audio_deltas, "agent_audio": capture.summary(), "backend_calls": len(getattr(backend, "calls", []))})
    if agent_wav_path is not None and capture.chunks:
        write_wav(agent_wav_path, capture.render(timing.get("t_end_ms", clock.now_ms())), cfg.audio_rate)
    outcome: Outcome | None = None
    try:
        outcome = score_trace(sc_r, trace.rows)
    except Exception as exc:
        error = error or f"score_trace:{type(exc).__name__}:{str(exc)[:160]}"
    run = ScenarioRun(scenario=sc, outcome=outcome, trace_path=trace_path, wav_path=wav_path, wall_s=time.monotonic() - t_wall, timing=timing, error=error, trace_rows=list(trace.rows))
    o = run.outcome
    say(f"{sc.scenario_id:48s} {run.wall_s:5.1f}s  sig={o.terminal_cause + '|' + o.module if o else '-'}  path={o.observed_path if o else '-'}" + (f"  error={error}" if error else ""))
    return run


async def run_scenarios_live(
    scenarios: Iterable[Scenario],
    cfg: LiveConfig,
    *,
    out_dir: Path,
    genome: Path | None = None,
    tts: TTSClient | SilenceTTS | None = None,
    concurrency: int | None = None,
    save_agent_audio: bool = False,
    schedule: str = "adaptive",
    log: Callable[[str], None] | None = None,
    backend_factory: Callable[[Scenario], Any] | None = None,
) -> list[ScenarioRun]:
    scenarios = list(scenarios)
    endpoints = cfg.all_ws()
    if concurrency is None:
        concurrency = len(endpoints)
    harness = load_harness(genome or cfg.genome)
    say = log or print
    if tts is None:
        tts = default_tts()
        if not tts.available():
            tts = SilenceTTS()
    out_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("traces", "audio"):
        (out_dir / sub).mkdir(exist_ok=True)
    say(f"live: {len(scenarios)} scenarios  genome={harness.genome.version}  frontend={cfg.frontend}  backend={cfg.backend_base_url}  tts={type(tts).__name__}  concurrency={concurrency}")
    from duplexagent.sim.tts.render import utterance_for

    utts = [u for sc in scenarios for t in sc.turns if (u := utterance_for(t, sc.audio.persona, sc.language)) is not None]
    t_syn = time.monotonic()
    tts.synth_many(utts)
    say(f"tts: {len(utts)} utterances ready in {time.monotonic() - t_syn:.1f}s (hits={getattr(tts, 'n_hits', 0)} synth={getattr(tts, 'n_synth', 0)})")
    sem = asyncio.Semaphore(max(1, concurrency))
    free: asyncio.Queue[str] = asyncio.Queue()
    for i in range(max(1, concurrency)):
        free.put_nowait(endpoints[i % len(endpoints)])

    async def one(sc: Scenario) -> ScenarioRun:
        async with sem:
            url = await free.get()
            try:
                return await run_scenario_live(
                    sc,
                    cfg.for_ws(url),
                    harness,
                    tts=tts,
                    trace_path=out_dir / "traces" / f"{sc.scenario_id}.jsonl",
                    wav_path=out_dir / "audio" / f"{sc.scenario_id}.user.wav",
                    agent_wav_path=(out_dir / "audio" / f"{sc.scenario_id}.agent.wav") if save_agent_audio else None,
                    schedule=schedule,
                    log=say,
                    backend_factory=backend_factory,
                )
            finally:
                free.put_nowait(url)

    runs = list(await asyncio.gather(*(one(s) for s in scenarios)))
    write_scenario_results(runs, out_dir, cfg)
    return runs


def write_scenario_results(runs: list[ScenarioRun], out_dir: Path, cfg: LiveConfig) -> dict[str, Any]:
    with (out_dir / "outcomes.jsonl").open("w", encoding="utf-8") as fh:
        for r in runs:
            fh.write(json.dumps(r.row(), ensure_ascii=False, default=str) + "\n")
    outs = [r.outcome for r in runs if r.outcome is not None]
    summary = {
        "n": len(runs),
        "errors": sum(1 for r in runs if r.error),
        "frontend": cfg.frontend,
        "backend": cfg.backend_base_url,
        "config": cfg.describe(),
        "harness": aggregate(outs) if outs else {},
        "signatures": Counter(f"{o.terminal_cause}|{o.module}" for o in outs).most_common(),
        "mean_wall_s": round(sum(r.wall_s for r in runs) / max(len(runs), 1), 1),
    }
    (out_dir / "score.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    return summary
