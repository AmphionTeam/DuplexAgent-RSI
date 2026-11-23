"""The exam: where a genome is run to be observed.

``sim``   Scripted interaction model, mock backend, virtual time. Deterministic, no
          keys, a few hundred conversations in seconds. Module judgments still go
          through a decision engine, chosen by ``decider``:

            lexical  offline stand-in; answers only from the words of the genome's own
                     decision specs (criteria in quotes, worked examples). Default.
            replay   a recorded cassette of real decision-model answers; a miss asks
                     the model when a key is set and records the answer.
            jev      the real decision model on every ask (cached within the round).
            off      no model: every decision takes its declared fallback.

          A scripted frontend does not read Policy text, so ``policy`` signatures are
          not targets at this level.

``live``  User audio goes into the live speech frontend and the worker is the real
          backend. Scenarios whose script demands a backend fault are dropped, because
          a real model cannot be told to fail on cue. Families in a language the
          frontend does not hear are dropped too. The decision model is whatever the
          environment configures (``DUPLEXAGENT_DECISION_*``).

The loop is the same at both levels. ``set_level`` selects one for the process.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from duplexagent.rsi.gate import ExecuteResult, GateConfig, GateVerdict
from duplexagent.rsi.observe import Observation
from duplexagent.rsi.patch import CandidatePatch, apply_patch, diff_summary, unified_diff, validate_patch
from duplexagent.sim.scenario import Scenario
from duplexagent.sim.scorer import aggregate

# Every harness module can move a live trace.
ACTIONABLE_MODULES = ("policy", "intake", "hold", "deliver", "memory", "worker", "assist", "conductor")
PROTECT_DEFAULT = 48

FAMILY_LANGUAGE = {"delegate.multilingual": "zh"}


class InfraError(RuntimeError):
    """A live observation lost more runs to the infrastructure than ``max_error_rate`` allows, twice."""


DECIDERS = ("lexical", "replay", "jev", "off")


@dataclass
class Level:
    name: str = "sim"  # sim | live
    decider: str = "lexical"  # sim only: lexical | replay | jev | off
    cassette: str | None = None  # replay: path of the cassette (JSONL)
    _engine: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.name not in ("sim", "live"):
            raise ValueError(f"unknown RSI level {self.name!r}: sim or live")
        if self.decider not in DECIDERS:
            raise ValueError(f"unknown decider {self.decider!r}: one of {DECIDERS}")

    def engine(self) -> Any:
        """One decision engine for the whole round: incumbent and candidates share its cache,
        so the same state under the same spec gets the same answer on both sides of a gate."""
        if self._engine is None:
            from duplexagent.decisions import DecisionEngine, LexicalTransport, NullTransport, ReplayTransport, transport_from_env

            if self.decider == "lexical":
                transport: Any = LexicalTransport()
            elif self.decider == "off":
                transport = NullTransport()
            elif self.decider == "replay":
                inner = transport_from_env("jev")
                inner = inner if getattr(inner, "blocking", False) else None  # no key: replay only
                transport = ReplayTransport(self.cassette or "runs/decisions/cassette.jsonl", inner)
            else:
                transport = transport_from_env("jev")
            self._engine = DecisionEngine(transport)
            self._engine.inline = True
        return self._engine

    def describe(self) -> dict[str, Any]:
        return {"level": self.name, **({"decider": self.decider, **({"cassette": self.cassette} if self.cassette else {})} if self.name == "sim" else {})}


_LEVEL = Level()


def set_level(level: Level) -> Level:
    global _LEVEL
    _LEVEL = level
    return level


def current_level() -> Level:
    return _LEVEL


def actionable_modules() -> tuple[str, ...]:
    if _LEVEL.name == "sim":
        return tuple(m for m in ACTIONABLE_MODULES if m != "policy")
    return ACTIONABLE_MODULES


def pool_filter(pool: list[Scenario]) -> tuple[list[Scenario], list[str]]:
    """Scenarios this level can realise, and what was dropped."""
    if _LEVEL.name == "sim":
        return list(pool), []
    return live_pool_filter(pool)


def _scripts_backend_fault(sc: Scenario) -> bool:
    return bool(sc.backend.fail) or any(bool(o.get("fail")) for o in sc.backend.per_task.values())


def live_pool_filter(pool: list[Scenario]) -> tuple[list[Scenario], list[str]]:
    from duplexagent.live.instances import live_capabilities

    dropped: list[str] = []
    langs = set(live_capabilities().languages)
    out = list(pool)
    if "*" not in langs:
        drop = {fam for fam, lang in FAMILY_LANGUAGE.items() if lang not in langs}
        out = [s for s in out if s.family not in drop]
        dropped += sorted(drop)
    n0 = len(out)
    out = [s for s in out if not _scripts_backend_fault(s)]
    if len(out) < n0:
        dropped.append("*.backend_failure (scripted backend fault; real backend)")
    return out, dropped


def protect_subset(protect: list[Scenario], size: int | None, *, salt: str = "duplexagent-protect-v1") -> list[Scenario]:
    from duplexagent.rsi.exam_planner import stratified_pick

    n = PROTECT_DEFAULT if size is None else size
    if n is None or n >= len(protect):
        return protect
    return stratified_pick(protect, n, salt=salt)


async def observe_at(genome_root: Path, pool: list[Scenario], *, pool_name: str, profiles: list[str], seeds: list[int], trace_dir: Path | None = None, keep_runs: bool = True) -> Observation:
    if _LEVEL.name == "sim":
        from duplexagent.rsi.observe import observe

        return await observe(genome_root, pool, pool_name=pool_name, profiles=profiles, seeds=seeds, trace_dir=trace_dir, keep_runs=keep_runs, decisions=_LEVEL.engine())
    return await _observe_live(genome_root, pool, pool_name=pool_name, trace_dir=trace_dir, keep_runs=keep_runs)


async def execute_at(patch: CandidatePatch, base_genome: Path, out_dir: Path, pool: list[Scenario], *, profiles: list[str], seeds: list[int], max_error_rate: float = 1.0) -> ExecuteResult:
    val = validate_patch(patch, base_genome)
    if not val.ok:
        return ExecuteResult(patch.candidate_id, val, None, None, error="validation_failed")
    gdir = apply_patch(patch, base_genome, out_dir / "genome")
    (out_dir / "diff.md").write_text(f"# {patch.candidate_id} vs {base_genome.name}\n\nmodules: {', '.join(val.modules)}\n\n```diff\n{unified_diff(base_genome, gdir)}```\n", encoding="utf-8")
    try:
        from duplexagent.harness import load_harness

        load_harness(gdir)
    except Exception as exc:  # noqa: BLE001
        return ExecuteResult(patch.candidate_id, val, gdir, None, diff=diff_summary(base_genome, gdir), error=f"load_failed:{type(exc).__name__}:{str(exc)[:200]}")
    try:
        obs = await observe_reliably(gdir, pool, pool_name="dev", profiles=profiles, seeds=seeds, trace_dir=out_dir / "traces", max_error_rate=max_error_rate)
    except InfraError as exc:
        return ExecuteResult(patch.candidate_id, val, gdir, None, diff=diff_summary(base_genome, gdir), error=f"infra_error:{str(exc)[:300]}")
    except Exception as exc:  # noqa: BLE001
        return ExecuteResult(patch.candidate_id, val, gdir, None, diff=diff_summary(base_genome, gdir), error=f"run_failed:{type(exc).__name__}:{str(exc)[:200]}")
    return ExecuteResult(patch.candidate_id, val, gdir, obs, diff=diff_summary(base_genome, gdir))


async def gate_b_at(base_genome: Path, cand_genome: Path, protect_pool: list[Scenario], *, profiles: list[str], seeds: list[int], cfg: GateConfig, sealed_dir: Path | None = None, ceilings: set[str] | None = None) -> GateVerdict:
    from duplexagent.rsi.gate import judge_gate_b

    base = await observe_reliably(base_genome, protect_pool, pool_name="protect", profiles=profiles, seeds=seeds, trace_dir=(sealed_dir / "base") if sealed_dir else None, max_error_rate=cfg.max_error_rate)
    cand = await observe_reliably(cand_genome, protect_pool, pool_name="protect", profiles=profiles, seeds=seeds, trace_dir=(sealed_dir / "cand") if sealed_dir else None, max_error_rate=cfg.max_error_rate)
    base.ceilings = set(ceilings or ())
    cand.ceilings = set(ceilings or ())
    verdict = judge_gate_b(base, cand, cfg)
    if sealed_dir is not None:
        sealed_dir.mkdir(parents=True, exist_ok=True)
        (sealed_dir / "gateB_detail.json").write_text(json.dumps({"base": base.to_json(), "cand": cand.to_json(), "passed": verdict.passed, "detail": verdict.detail}, indent=1, default=str), encoding="utf-8")
    return verdict


async def observe_reliably(genome_root: Path, pool: list[Scenario], *, pool_name: str, profiles: list[str], seeds: list[int], trace_dir: Path | None, max_error_rate: float, keep_runs: bool = False, retries: int = 1) -> Observation:
    last: Observation | None = None
    for attempt in range(retries + 1):
        td = trace_dir if attempt == 0 or trace_dir is None else trace_dir.with_name(trace_dir.name + f"_retry{attempt}")
        obs = await observe_at(genome_root, pool, pool_name=pool_name, profiles=profiles, seeds=seeds, trace_dir=td, keep_runs=keep_runs)
        if obs.error_rate() <= max_error_rate:
            return obs
        last = obs
    assert last is not None
    raise InfraError(f"{last.n_errors()}/{last.n_scheduled or '?'} scenario runs lost to the infrastructure ({last.error_rate():.0%} > {max_error_rate:.0%}) on {retries + 1} attempts; sample: {next(iter(next(iter(last.errors.values()), {}).values()), '')[:160]}")


async def _observe_live(genome_root: Path, pool: list[Scenario], *, pool_name: str, trace_dir: Path | None, keep_runs: bool) -> Observation:
    import tempfile

    from duplexagent.harness import load_harness
    from duplexagent.live.config import LiveConfig
    from duplexagent.live.scenario_runner import run_scenarios_live
    from duplexagent.rsi.principles import check_traces
    from duplexagent.sim.simulator import SimRun

    cfg = LiveConfig()
    out_dir = trace_dir / "live" if trace_dir else Path(tempfile.mkdtemp(prefix="duplexagent-live-"))
    runs = await run_scenarios_live(pool, cfg, out_dir=out_dir, genome=genome_root, concurrency=None, log=print)
    harness = load_harness(genome_root)
    prof = f"{cfg.frontend}_real"
    errors = {r.scenario.scenario_id: str(r.error)[:200] for r in runs if r.error}
    outs = [r.outcome for r in runs if r.outcome is not None and not r.error]
    sim_runs = []
    traces: list[tuple[str, list[dict[str, Any]]]] = []
    for r in runs:
        if r.outcome is None or r.error:
            continue
        rows = list(r.trace_rows)
        if not rows and r.trace_path and Path(r.trace_path).exists():
            from duplexagent.core.trace import TraceLogger

            rows = TraceLogger.load(Path(r.trace_path))
        sim_runs.append(SimRun(scenario=r.scenario, seed=0, trace_rows=rows, outcome=r.outcome, trace_path=r.trace_path))
        traces.append((f"{r.scenario.scenario_id}#0@{prof}", rows))
    prep = check_traces(traces)
    return Observation(
        genome=harness.genome.version,
        pool=pool_name,
        profiles=[prof],
        seeds=[0],
        metrics={prof: aggregate(outs)},
        outcomes={prof: outs},
        runs={prof: sim_runs} if keep_runs else {},
        principles={"ok": prep.ok, "violations": prep.summary(), "examples": prep.violations[:10]},
        errors={prof: errors} if errors else {},
        n_scheduled=len(runs),
    )
