"""Candidate execution, the development gate, and the protection gate.

The code names are ``execute``, ``gate_a``, and ``gate_b``. On disk the
verdicts are ``gateA.json`` and ``gateB.json``.

execute  validate the patch, build a candidate genome, check the six
         invariants on a smoke pool, then observe the development set on the
         same profiles and seeds as the round, so the comparison is paired.
gate A   development gate, visible to the Harness Editor. More wins than
         losses, invariants held, and no cause regresses past the tolerance.
         The report of which signatures moved goes back to the editor.
gate B   protection gate. The protection set is sealed. At least as many
         wins as losses, and the invariants hold. Only PASS or FAIL is written
         where the editor can read it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from duplexagent.rsi.observe import Observation, observe
from duplexagent.rsi.patch import CandidatePatch, ValidationResult, apply_patch, diff_summary, unified_diff, validate_patch
from duplexagent.sim.generate.directed import signatures
from duplexagent.sim.scenario import Scenario


@dataclass
class GateConfig:
    min_target_reduction: float = 0.2  # targeted signature count must drop by >= 20% (relative)
    max_objective_drop: float = 0.02  # objective may not decrease by more than this
    max_cause_regression: int = 3  # any other cause may grow by at most this many scenarios (per profile)
    protect_tolerance: float = 0.02  # gate B: objective may be lower than incumbent by at most this
    # the objective must rise by at least this much when the comparison is exact
    min_objective_gain: float = 0.02
    # global scope: actionable failures (every cause but none / frontend_perception) must not grow
    max_failure_growth: int = 0
    # global scope: a candidate that removes many failures may add a few elsewhere. The per-cause
    # allowance grows with the failures it fixed.
    regression_share_of_fixed: float = 0.1
    # --- stochastic levels (real frontend / real backend) --------------------------------------
    # paired: judge on the scenario runs that completed on both sides and count per-scenario flips
    # (fail->clean = win, clean->fail = loss). Under no real change, wins and losses are a fair coin,
    # so the noise floor of ``net = wins - losses`` is about sqrt(wins + losses). A fixed objective
    # tolerance of one scenario is below the run-to-run swing of a live frontend.
    paired: bool = True
    noise_k: float = 1.0  # net must beat noise_k * sqrt(wins + losses) ...
    min_net: int = 2  # ... and at least this many scenarios
    # ratchet (live levels): one paired comparison cannot resolve a fix of a few scenarios when
    # most of the remaining failures are noise or a frontend ceiling. The gates then only ask
    # whether the candidate improved on the paired runs, and whether that holds on the protect pool:
    #   gate A: wins > losses on the dev pool (strictly more scenarios fixed than broken), no cause
    #           regression beyond the tolerance, principles hold. What moved is reported
    #           (detail.moved / addressed_delta), never enforced: a change may fix rows it did not
    #           name, and that is still a fix.
    #   gate B: wins >= losses on the sealed protect pool.
    # Among gate-A passers the best paired net goes to gate B. A change with no effect can still
    # pass both gates; it changes nothing, and the next round's baseline measures HEAD again.
    ratchet: bool = True
    # a run the infrastructure lost (connection / DNS / account) says nothing about the genome; above
    # this share the observation is repeated once, then declared invalid instead of scored
    max_error_rate: float = 0.15

    def noise_floor(self, wins: int, losses: int) -> int:
        import math

        return max(self.min_net, int(math.ceil(self.noise_k * math.sqrt(max(wins + losses, 1)))))


@dataclass
class ExecuteResult:
    candidate_id: str
    validation: ValidationResult
    genome_dir: Path | None
    observation: Observation | None
    diff: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "valid": self.validation.ok,
            "validation_errors": self.validation.errors,
            "touched": self.validation.touched,
            "modules": self.validation.modules,
            "diff": self.diff,
            "error": self.error,
            "objective": self.observation.objective() if self.observation else None,
            "metrics": self.observation.metrics if self.observation else None,
            "principles": self.observation.principles if self.observation else None,
        }


async def execute(
    patch: CandidatePatch,
    base_genome: Path,
    out_dir: Path,
    pool: list[Scenario],
    *,
    profiles: list[str],
    seeds: list[int],
) -> ExecuteResult:
    val = validate_patch(patch, base_genome)
    if not val.ok:
        return ExecuteResult(patch.candidate_id, val, None, None, error="validation_failed")
    gdir = apply_patch(patch, base_genome, out_dir / "genome")
    # the archived diff is what later proposers read: the full history stays on disk
    (out_dir / "diff.md").write_text(f"# {patch.candidate_id} vs {base_genome.name}\n\nmodules: {', '.join(val.modules)}\n\n```diff\n{unified_diff(base_genome, gdir)}```\n", encoding="utf-8")
    try:
        # smoke: does it even load and run one scenario?
        from duplexagent.harness import load_harness

        load_harness(gdir)
    except Exception as exc:
        return ExecuteResult(patch.candidate_id, val, gdir, None, diff=diff_summary(base_genome, gdir), error=f"load_failed:{type(exc).__name__}:{str(exc)[:200]}")
    try:
        obs = await observe(gdir, pool, pool_name="dev", profiles=profiles, seeds=seeds, keep_runs=False)
    except Exception as exc:
        return ExecuteResult(patch.candidate_id, val, gdir, None, diff=diff_summary(base_genome, gdir), error=f"run_failed:{type(exc).__name__}:{str(exc)[:200]}")
    return ExecuteResult(patch.candidate_id, val, gdir, obs, diff=diff_summary(base_genome, gdir))


# --------------------------------------------------------------------------- #


@dataclass
class GateVerdict:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {"passed": self.passed, "reasons": self.reasons, "detail": self.detail}


def _sig_counts(obs: Observation) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for prof, outs in obs.outcomes.items():
        out[prof] = {s.key: s.count for s in signatures(outs, top_k=200)}
    return out


def _cause_counts(obs: Observation) -> dict[str, dict[str, int]]:
    return {prof: dict(m.get("causes", {})) for prof, m in obs.metrics.items()}


def _pair(base: Observation, cand: Observation, cfg: GateConfig, detail: dict[str, Any]) -> tuple[Observation, Observation]:
    """Paired levels: restrict both sides to the runs that completed on both and record the flips."""
    if not cfg.paired:
        return base, cand
    from duplexagent.rsi.observe import paired

    b, c, stats = paired(base, cand)
    detail["paired"] = {**stats, "noise_floor": cfg.noise_floor(stats["wins"], stats["losses"]), "errors_base": base.n_errors(), "errors_cand": cand.n_errors()}
    return b, c


def _objective_dropped(base: Observation, cand: Observation, cfg: GateConfig, detail: dict[str, Any]) -> str | None:
    detail["objective_before"], detail["objective_after"] = base.objective(), cand.objective()
    if cfg.paired and "paired" in detail:
        p = detail["paired"]
        if p["net"] < -p["noise_floor"]:
            return f"objective dropped beyond noise: {p['wins']} scenarios fixed vs {p['losses']} broken (net {p['net']}, floor {p['noise_floor']}; {base.objective()} -> {cand.objective()})"
        return None
    if cand.objective() < base.objective() - cfg.max_objective_drop:
        return f"objective dropped {base.objective()} -> {cand.objective()}"
    return None


def _objective_improved(base: Observation, cand: Observation, cfg: GateConfig, detail: dict[str, Any]) -> str | None:
    b_obj, c_obj = base.objective(), cand.objective()
    detail["objective_before"], detail["objective_after"] = b_obj, c_obj
    if cfg.paired and "paired" in detail:
        p = detail["paired"]
        if cfg.ratchet:
            # "improved" = strictly more scenarios fixed than broken; a tie is not an improvement
            if p["net"] < 1:
                return f"no improvement over HEAD: {p['wins']} scenarios fixed vs {p['losses']} broken (net {p['net']}; {b_obj} -> {c_obj})"
            return None
        if p["net"] < p["noise_floor"]:
            return f"objective did not rise beyond noise: {p['wins']} scenarios fixed vs {p['losses']} broken (net {p['net']}, need >= {p['noise_floor']}; {b_obj} -> {c_obj})"
        return None
    if c_obj < b_obj + cfg.min_objective_gain:
        return f"objective did not improve enough ({b_obj} -> {c_obj}, need +{cfg.min_objective_gain:g})"
    return None


def _cause_regressions(base: Observation, cand: Observation, allowed: int) -> list[str]:
    regress: list[str] = []
    b_c, c_c = _cause_counts(base), _cause_counts(cand)
    for prof in b_c:
        for cause, n_after in c_c.get(prof, {}).items():
            if cause in ("none", "frontend_perception"):  # perception is the microphone's, not the patch's
                continue
            n_before = b_c[prof].get(cause, 0)
            if n_after - n_before > allowed:
                regress.append(f"{prof}:{cause} {n_before}->{n_after}")
    return regress


def gate_a(base: Observation, cand: Observation, target_signature: str, cfg: GateConfig) -> GateVerdict:
    reasons: list[str] = []
    detail: dict[str, Any] = {}
    # principles
    if not cand.principles.get("ok", False):
        reasons.append(f"principle violations: {cand.principles.get('violations')}")
    base, cand = _pair(base, cand, cfg, detail)
    # targeted signature
    b_sig, c_sig = _sig_counts(base), _sig_counts(cand)
    from duplexagent.sim.generate.directed import sig_matches

    b_t = sum(n for p in b_sig for k, n in b_sig[p].items() if sig_matches(k, target_signature))
    c_t = sum(n for p in b_sig for k, n in c_sig.get(p, {}).items() if sig_matches(k, target_signature))
    detail["target_before"], detail["target_after"] = b_t, c_t
    if b_t > 0 and (b_t - c_t) / b_t < cfg.min_target_reduction:
        reasons.append(f"targeted signature {target_signature} did not shrink enough ({b_t} -> {c_t})")
    # objective
    dropped = _objective_dropped(base, cand, cfg, detail)
    if dropped:
        reasons.append(dropped)
    # regressions per cause
    regress = _cause_regressions(base, cand, cfg.max_cause_regression)
    if regress:
        reasons.append("cause regressions: " + ", ".join(regress))
    detail["regressions"] = regress
    return GateVerdict(passed=not reasons, reasons=reasons, detail=detail)


def _actionable_failures(obs: Observation) -> int:
    """Failing scenario-runs the genome can act on (every cause but none / frontend_perception).
    A declared ceiling is still a failure."""
    return sum(1 for outs in obs.outcomes.values() for o in outs if o.terminal_cause not in ("none", "frontend_perception") and not obs.is_ok(o))


def gate_a_global(base: Observation, cand: Observation, cfg: GateConfig, *, addresses: list[str] | None = None) -> GateVerdict:
    """Gate A for a *global* round: no single target. The candidate must

    * hold the principles,
    * raise the objective by at least ``cfg.min_objective_gain`` (dev pool, paired seeds),
    * not grow the number of actionable failures by more than ``cfg.max_failure_growth``,
    * not regress any cause by more than ``cfg.max_cause_regression`` (per profile) - a fix may not
      simply trade one failure class for another.

    ``detail`` carries the per-signature before/after table (``signatures``, ``improved``,
    ``regressed``) so the proposer's refine loop sees *what* moved, plus ``target_before/after``
    (= actionable failures) so the round's ranking code reads the same keys either way.
    ``addresses`` (signature keys the candidate claimed) is reported, never enforced.
    """
    reasons: list[str] = []
    detail: dict[str, Any] = {}
    if not cand.principles.get("ok", False):
        reasons.append(f"principle violations: {cand.principles.get('violations')}")
    base, cand = _pair(base, cand, cfg, detail)
    improved = _objective_improved(base, cand, cfg, detail)
    if improved:
        reasons.append(improved)
    b_f, c_f = _actionable_failures(base), _actionable_failures(cand)
    detail["target_before"], detail["target_after"] = b_f, c_f
    detail["failures_before"], detail["failures_after"] = b_f, c_f
    # ratchet: the paired net already says whether more was broken than fixed; the raw count
    # differs from it only through fail->fail cause changes, which the per-cause check covers
    if not cfg.ratchet and c_f - b_f > cfg.max_failure_growth:
        reasons.append(f"actionable failures grew {b_f} -> {c_f}")
    # per-cause regressions: the allowance scales with what the candidate fixed overall
    allowed = max(cfg.max_cause_regression, int(cfg.regression_share_of_fixed * max(0, b_f - c_f)))
    detail["cause_regression_allowed"] = allowed
    regress = _cause_regressions(base, cand, allowed)
    if regress:
        reasons.append("cause regressions: " + ", ".join(regress))
    detail["regressions"] = regress
    # per-signature table (summed over profiles; frontend_perception excluded; ceilings flagged)
    b_sig, c_sig = _sig_counts(base), _sig_counts(cand)
    keys = {k for p in b_sig for k in b_sig[p]} | {k for p in c_sig for k in c_sig[p]}
    table: dict[str, dict[str, int]] = {}
    for k in sorted(keys):
        if k.split("|")[1] == "frontend":
            continue
        nb = sum(b_sig[p].get(k, 0) for p in b_sig)
        nc = sum(c_sig[p].get(k, 0) for p in c_sig)
        table[k] = {"before": nb, "after": nc, "delta": nc - nb, **({"ceiling": True} if k in base.ceilings else {})}
    if base.ceilings:
        detail["ceilings"] = sorted(base.ceilings)
    detail["signatures"] = table
    detail["improved"] = sorted((k for k, v in table.items() if v["delta"] < 0), key=lambda k: table[k]["delta"])
    detail["regressed"] = sorted((k for k, v in table.items() if v["delta"] > 0), key=lambda k: -table[k]["delta"])
    if addresses:
        detail["addresses"] = {k: table.get(k, {"before": 0, "after": 0, "delta": 0}) for k in addresses}
    # What the candidate claimed versus what moved is reported, never enforced. Enforcing the
    # claim would reject a change that fixed rows it did not name. The experience index shows
    # both, so the next proposer can tell an accidental fix from a claimed one.
    claimed = list(addresses or [])
    if claimed:
        detail["addressed_delta"] = sum(table.get(k, {"delta": 0})["delta"] for k in claimed)
    detail["moved"] = {k: table[k]["delta"] for k in (detail["improved"] + detail["regressed"])}
    detail["moved"] = dict(sorted(detail["moved"].items(), key=lambda kv: kv[1])[:5] + [kv for kv in sorted(detail["moved"].items(), key=lambda kv: -kv[1])[:4] if kv[1] > 0])
    return GateVerdict(passed=not reasons, reasons=reasons, detail=detail)


async def gate_b(
    base_genome: Path,
    cand_genome: Path,
    protect_pool: list[Scenario],
    *,
    profiles: list[str],
    seeds: list[int],
    cfg: GateConfig,
    sealed_dir: Path | None = None,
    ceilings: set[str] | None = None,
) -> GateVerdict:
    """Sealed evaluation. Writes full detail only under ``sealed_dir`` (never
    visible); returns PASS/FAIL with no further information."""
    base = await observe(base_genome, protect_pool, pool_name="protect", profiles=profiles, seeds=seeds, keep_runs=False)
    cand = await observe(cand_genome, protect_pool, pool_name="protect", profiles=profiles, seeds=seeds, keep_runs=False)
    base.ceilings = set(ceilings or ())
    cand.ceilings = set(ceilings or ())
    verdict = judge_gate_b(base, cand, cfg)
    if sealed_dir is not None:
        sealed_dir.mkdir(parents=True, exist_ok=True)
        import json

        (sealed_dir / "gateB_detail.json").write_text(json.dumps({"base": base.to_json(), "cand": cand.to_json(), "passed": verdict.passed, "detail": verdict.detail}, indent=1, default=str), encoding="utf-8")
    return verdict


def judge_gate_b(base: Observation, cand: Observation, cfg: GateConfig) -> GateVerdict:
    """Principles hold, and the candidate is not worse than the incumbent. On the open
    path that is ``wins >= losses``. Only PASS/FAIL and the two objectives leave this
    function; the detail stays in-process for tie-breaking and is not shown to the proposer."""
    detail: dict[str, Any] = {}
    b, c = _pair(base, cand, cfg, detail)
    if cfg.paired and "paired" in detail:
        p = detail["paired"]
        # ratchet: not worse on the sealed pool means wins >= losses, not "within the floor" - with
        # gate A relaxed to the same rule this is the second independent draw a change must survive
        not_worse = p["net"] >= 0 if cfg.ratchet else p["net"] >= -p["noise_floor"]
    else:
        not_worse = c.objective() >= b.objective() - cfg.protect_tolerance
    ok = bool(cand.principles.get("ok", False)) and not_worse
    return GateVerdict(passed=ok, reasons=[] if ok else ["FAIL"], detail={"protect_objective": c.objective(), "protect_base": b.objective(), **({"paired": detail["paired"]} if "paired" in detail else {})})
