"""Virtual-time simulator: one test conversation against a harness snapshot.

    conversation x (scripted interaction model, seed) -> trace -> outcome and failure signature

The interaction model is scripted (``duplexagent.frontends.sim``), the backend is a
mock, and time is virtual, so a pool of a few hundred conversations runs in seconds
with no keys. Module judgments go through a decision engine like in a live session;
the default here is the offline ``LexicalTransport`` (deterministic, answers only from
the words of the genome's own decision specs). Pass ``decisions=`` to run the same
conversations against a recorded cassette or the real model.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from duplexagent.backends.mock import MockBackend, MockBackendScript
from duplexagent.core.clock import VirtualClock
from duplexagent.core.session import HarnessSession
from duplexagent.core.trace import TraceLogger
from duplexagent.decisions import DecisionEngine, LexicalTransport
from duplexagent.frontends.sim import FrontendBehavior, SimFrontend
from duplexagent.harness import Harness, load_harness
from duplexagent.sim.scenario import Scenario
from duplexagent.sim.scorer import Outcome, score_trace


@dataclass
class SimRun:
    scenario: Scenario
    seed: int
    trace_rows: list[dict[str, Any]]
    outcome: Outcome
    trace_path: Path | None = None
    frontend_notes: list[dict[str, Any]] = field(default_factory=list)
    frontend_draws: list[dict[str, Any]] = field(default_factory=list)


def max_backend_ms(sc: Scenario) -> int:
    return max([sc.backend.latency_ms] + [int(o.get("latency_ms", 0)) for o in sc.backend.per_task.values()])


def _backend_scripts(sc: Scenario) -> list[MockBackendScript]:
    scripts = [MockBackendScript(latency_ms=sc.backend.latency_ms, fail=sc.backend.fail, partials=list(sc.backend.partials))]
    for task in sc.expected.tasks:
        over = sc.backend.per_task.get(task.label, {})
        match = task.objective_contains[0] if task.objective_contains else ""
        if not match and task.spoken_answer == "":
            continue
        scripts.insert(
            0,
            MockBackendScript(
                match=match,
                latency_ms=int(over.get("latency_ms", sc.backend.latency_ms)),
                fail=bool(over.get("fail", sc.backend.fail)),
                answer=over.get("answer", task.spoken_answer or None),
                partials=list(over.get("partials", sc.backend.partials)),
            ),
        )
    return scripts


async def run_scenario(
    sc: Scenario,
    harness: Harness,
    *,
    behavior: FrontendBehavior | None = None,
    seed: int = 0,
    trace_path: Path | None = None,
    tail_ms: int = 20_000,
    decisions: DecisionEngine | None = None,
) -> SimRun:
    clock = VirtualClock()
    beh = (behavior or FrontendBehavior.perfect()).model_copy(update=sc.frontend_profile) if sc.frontend_profile else (behavior or FrontendBehavior.perfect())
    # decorrelate stochastic frontend draws across scenarios while keeping runs reproducible
    fe_seed = int.from_bytes(hashlib.sha1(f"{sc.scenario_id}|{seed}".encode()).digest()[:4], "big")
    frontend = SimFrontend(clock, beh, seed=fe_seed)
    backend = MockBackend(clock, _backend_scripts(sc))
    trace = TraceLogger(trace_path, session_id=f"{sc.scenario_id}#{seed}")
    engine = decisions or DecisionEngine(LexicalTransport())
    engine.inline = True
    session = HarnessSession(harness, frontend, backend, clock=clock, trace=trace, decisions=engine)
    frontend.sink = session.on_event
    trace.log(0, "sim", "scenario", scenario_id=sc.scenario_id, family=sc.family, dynamics=sc.dynamics, seed=seed, behavior=beh.model_dump(), expected=sc.expected.model_dump())
    await session.start()

    async def fire(turn):
        await clock.sleep(turn.t_ms)
        trace.log(clock.now_ms(), "sim", "user_turn", intent=turn.intent, text=turn.text, expects_handoff=turn.expects_handoff, tool=turn.handoff_tool, duration_ms=turn.duration())
        await frontend.user_turn(turn, clock.now_ms())

    turn_tasks = [asyncio.create_task(fire(t)) for t in sc.turns]
    # Soft horizon: after the last scripted turn plus a quiet tail we stop as
    # soon as the session is idle (no active tasks) and the frontend is silent.
    # Hard horizon: bounds runaway scenarios (very slow backends, stuck loops).
    soft_horizon = sc.end_ms + tail_ms
    hard_horizon = sc.end_ms + max(tail_ms, 20_000) + max_backend_ms(sc) + 30_000
    idle_spins = 0

    def settled() -> bool:
        return all(t.done() for t in turn_tasks) and session.idle() and not frontend.busy

    while True:
        for _ in range(4):  # let freshly spawned coroutines register their sleepers
            await asyncio.sleep(0)
        nxt = clock.next_deadline()
        if nxt is None:
            if settled():
                break
            idle_spins += 1
            if idle_spins > 50:  # nothing is sleeping yet everything claims to be busy: bail out
                break
            continue
        idle_spins = 0
        if nxt > hard_horizon or (nxt > soft_horizon and settled()):
            break
        await clock.advance_to(nxt)
        if clock.now_ms() > sc.end_ms and settled() and clock.next_deadline() is None:
            break
    await clock.advance_to(min(clock.now_ms() + 50, hard_horizon))
    for t in turn_tasks:
        if not t.done():
            t.cancel()
    await session.close()
    outcome = score_trace(sc, trace.rows)
    return SimRun(scenario=sc, seed=seed, trace_rows=trace.rows, outcome=outcome, trace_path=trace_path, frontend_notes=frontend.spoken, frontend_draws=frontend.draws)


async def run_suite(
    scenarios: Iterable[Scenario],
    *,
    genome_root: str | Path | None = None,
    harness: Harness | None = None,
    behavior: FrontendBehavior | None = None,
    seeds: Iterable[int] = (0,),
    out_dir: Path | None = None,
    concurrency: int = 16,
    decisions: DecisionEngine | None = None,
) -> list[SimRun]:
    harness = harness or load_harness(genome_root)
    decisions = decisions or DecisionEngine(LexicalTransport())  # one engine: its cache is shared by the suite
    decisions.inline = True  # virtual time: a networked decider is asked inline (see DecisionEngine.inline)
    scenarios = list(scenarios)
    seeds = list(seeds)
    sem = asyncio.Semaphore(concurrency)
    if out_dir is not None:
        (out_dir / "traces").mkdir(parents=True, exist_ok=True)

    async def one(sc: Scenario, seed: int) -> SimRun:
        async with sem:
            tp = (out_dir / "traces" / f"{sc.scenario_id}.s{seed}.jsonl") if out_dir else None
            return await run_scenario(sc, harness, behavior=behavior, seed=seed, trace_path=tp, decisions=decisions)

    runs = await asyncio.gather(*(one(sc, s) for sc in scenarios for s in seeds))
    if out_dir is not None:
        with (out_dir / "outcomes.jsonl").open("w", encoding="utf-8") as fh:
            for r in runs:
                fh.write(json.dumps({"scenario_id": r.scenario.scenario_id, "seed": r.seed, **r.outcome.model_dump()}, ensure_ascii=False) + "\n")
    return list(runs)
