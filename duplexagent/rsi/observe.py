"""Observer and Diagnoser.

The Observer runs one exam against a genome and returns per-conversation
outcomes and traces. The Diagnoser aligns each trace with the expected
behaviour and writes the failure signature (cause, module, pattern). It
ranks the actionable signatures and packs a few traces for the Exam Planner
and the Harness Editor. Both are deterministic given the genome, the pool,
the profiles, and the seeds.

A scripted interaction model does not read Policy text, so a signature
attributed to ``policy`` is left out of the editor's targets unless the
profile is ``brain="llm"`` or the model is live. Perception failures stay
out of the collaboration score.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from duplexagent.frontends.sim import FrontendBehavior
from duplexagent.harness import load_harness
from duplexagent.sim.generate.directed import Signature, outcome_key, signatures
from duplexagent.sim.scenario import Scenario
from duplexagent.sim.scorer import Outcome, aggregate
from duplexagent.sim.simulator import SimRun, run_suite
from duplexagent.rsi.principles import check_traces

PROFILES: dict[str, FrontendBehavior] = {
    "perfect": FrontendBehavior.perfect(),
    "noisy": FrontendBehavior.noisy(),
    "text_marker": FrontendBehavior.text_marker(),
}


@dataclass
class Observation:
    genome: str
    pool: str
    profiles: list[str]
    seeds: list[int]
    metrics: dict[str, dict[str, Any]]  # profile -> aggregate
    outcomes: dict[str, list[Outcome]]  # profile -> outcomes
    runs: dict[str, list[SimRun]] = field(default_factory=dict)
    principles: dict[str, Any] = field(default_factory=dict)
    # live levels: scenario runs the infrastructure lost (connection, DNS, account) are not in
    # ``outcomes`` or ``metrics``. A session that never ran says nothing about the genome, and
    # scoring it as a missed delegation makes unrelated candidates fail with the same numbers.
    errors: dict[str, dict[str, str]] = field(default_factory=dict)
    n_scheduled: int = 0  # scenario runs attempted (outcomes + errors), 0 = not tracked (sim levels)
    # signature keys declared frontend ceilings (rsi.ceilings). A ceiling is a signature the loop
    # has stopped targeting: it is left out of the ranked diagnosis and the curator does not mint
    # new items for it. The failing runs stay in the objective and in the paired win/loss count.
    # Set by the loop on base and candidate alike.
    ceilings: set[str] = field(default_factory=set)

    # scalar objective used by gates: mean over profiles of a weighted collaboration score
    def objective(self) -> float:
        return round(sum(score(m) for m in self.metrics.values()) / max(len(self.metrics), 1), 4)

    def objective_raw(self) -> float:
        """Equals ``objective``. Ceiling runs stay in the denominator; the field remains so a
        reader of ``observation.json`` still finds it."""
        return self.objective()

    def is_ok(self, o: Outcome) -> bool:
        """Clean, or failing because the frontend's VAD/ASR never delivered the user's words
        (``frontend_perception``, already outside the objective). A declared ceiling is still a
        failure: it stays in the denominator and counts in the paired win/loss comparison."""
        return o.terminal_cause in ("none", "frontend_perception")

    def n_errors(self) -> int:
        return sum(len(e) for e in self.errors.values())

    def error_rate(self) -> float:
        n = self.n_scheduled or (sum(len(o) for o in self.outcomes.values()) + self.n_errors())
        return round(self.n_errors() / n, 4) if n else 0.0

    def to_json(self) -> dict[str, Any]:
        return {
            "genome": self.genome,
            "pool": self.pool,
            "profiles": self.profiles,
            "seeds": self.seeds,
            "objective": self.objective(),
            **({"objective_raw": self.objective_raw(), "ceilings": sorted(self.ceilings)} if self.ceilings else {}),
            "n_errors": self.n_errors(),
            "error_rate": self.error_rate(),
            "errors": self.errors,
            "metrics": self.metrics,
            "principles": self.principles,
            "signatures": {p: [_sig_json(s) for s in signatures(o, top_k=12)] for p, o in self.outcomes.items()},
            "decisions": self.decision_report(),
            "outcomes": {p: [o.model_dump() for o in outs] for p, outs in self.outcomes.items()},
        }

    def decision_report(self) -> dict[str, Any]:
        """Per decision id: how often asked, where the value came from, why the model's
        answer was not kept, and the failing signatures it sits in (``rsi.decision_report``)."""
        from duplexagent.rsi.decision_report import decision_report

        return decision_report(self)

    def restricted(self, keep: dict[str, set[str]]) -> "Observation":
        """Copy with only the outcomes whose ``scenario_id`` is in ``keep[profile]``; metrics are
        recomputed. Used for paired comparisons (same scenarios on both sides)."""
        outcomes = {p: [o for o in outs if o.scenario_id in keep.get(p, set())] for p, outs in self.outcomes.items()}
        return Observation(
            genome=self.genome,
            pool=self.pool,
            profiles=list(self.profiles),
            seeds=list(self.seeds),
            metrics={p: aggregate(outs) for p, outs in outcomes.items()},
            outcomes=outcomes,
            runs={},
            principles=self.principles,
            errors=self.errors,
            n_scheduled=self.n_scheduled,
            ceilings=set(self.ceilings),
        )


def paired(base: Observation, cand: Observation) -> tuple[Observation, Observation, dict[str, Any]]:
    """Restrict both observations to the scenario runs that completed on *both* sides (a run lost
    to the infrastructure on either side is dropped from both) and count per-scenario flips:
    ``wins`` = failing on base, clean on cand; ``losses`` = the reverse. With ``k`` seeds an outcome
    list holds each scenario ``k`` times; pairing is by position within the scenario's runs.
    A declared ceiling is a failure on that side, the same as any other genome-visible cause."""
    keep: dict[str, set[str]] = {}
    wins = losses = ties = 0
    ceilings = set(base.ceilings) | set(cand.ceilings)
    cand.ceilings = ceilings
    base.ceilings = ceilings
    for prof in base.outcomes:
        b_ids = {o.scenario_id for o in base.outcomes[prof]}
        c_ids = {o.scenario_id for o in cand.outcomes.get(prof, [])}
        common = b_ids & c_ids
        keep[prof] = common
        b_by: dict[str, list[bool]] = {}
        c_by: dict[str, list[bool]] = {}
        for o in base.outcomes[prof]:
            if o.scenario_id in common:
                b_by.setdefault(o.scenario_id, []).append(base.is_ok(o))
        for o in cand.outcomes.get(prof, []):
            if o.scenario_id in common:
                c_by.setdefault(o.scenario_id, []).append(cand.is_ok(o))
        for sid in common:
            for b_ok, c_ok in zip(b_by[sid], c_by[sid]):
                if b_ok == c_ok:
                    ties += 1
                elif c_ok:
                    wins += 1
                else:
                    losses += 1
    n_pairs = wins + losses + ties
    dropped = sum(len(base.outcomes[p]) for p in base.outcomes) + sum(len(cand.outcomes[p]) for p in cand.outcomes) - 2 * n_pairs
    stats = {"n_pairs": n_pairs, "wins": wins, "losses": losses, "ties": ties, "net": wins - losses, "unpaired_dropped": dropped}
    return base.restricted(keep), cand.restricted(keep), stats


def score(agg: dict[str, Any]) -> float:
    """Collaboration score in [0,1]: the fraction of scenarios with no failure
    signature, penalised for principle-relevant metrics. Simple and monotone
    so gates are interpretable; per-cause metrics are reported alongside."""
    causes = agg.get("causes", {})
    # scenarios whose failure the frontend's ASR/VAD explains are outside the harness's reach:
    # they leave the denominator so a noisy microphone neither hides nor fakes progress.
    # A declared ceiling does not: that failure stays in the denominator.
    n = (agg.get("n", 0) - causes.get("frontend_perception", 0)) or 1
    clean = causes.get("none", 0) / n
    coll = agg.get("collaboration", {})
    penalty = 0.0
    for k in ("stale_delivery", "duplicate_delivery"):
        v = coll.get(k)
        if v:
            penalty += v
    return round(max(0.0, clean - penalty), 4)


def _sig_json(s: Signature) -> dict[str, Any]:
    return {"key": s.key, "cause": s.cause, "module": s.module, "dynamic": s.dynamic, "count": s.count, "families": dict(s.families), "examples": s.examples}


async def observe(
    genome_root: Path,
    pool: list[Scenario],
    *,
    pool_name: str,
    profiles: list[str],
    seeds: list[int],
    trace_dir: Path | None = None,
    keep_runs: bool = True,
    decisions: Any | None = None,
) -> Observation:
    """``decisions``: the ``DecisionEngine`` every simulated session asks (default: offline lexical)."""
    harness = load_harness(genome_root)
    metrics: dict[str, dict[str, Any]] = {}
    outcomes: dict[str, list[Outcome]] = {}
    runs_by: dict[str, list[SimRun]] = {}
    all_traces: list[tuple[str, list[dict[str, Any]]]] = []
    for prof in profiles:
        beh = PROFILES[prof]
        out_dir = (trace_dir / prof) if trace_dir else None
        runs = await run_suite(pool, harness=harness, behavior=beh, seeds=seeds, out_dir=out_dir, decisions=decisions)
        outs = [r.outcome for r in runs]
        metrics[prof] = aggregate(outs)
        outcomes[prof] = outs
        if keep_runs:
            runs_by[prof] = runs
        all_traces += [(f"{r.scenario.scenario_id}#{r.seed}@{prof}", r.trace_rows) for r in runs]
    prep = check_traces(all_traces)
    return Observation(
        genome=harness.genome.version,
        pool=pool_name,
        profiles=profiles,
        seeds=seeds,
        metrics=metrics,
        outcomes=outcomes,
        runs=runs_by,
        principles={"ok": prep.ok, "violations": prep.summary(), "examples": prep.violations[:10]},
    )


# --------------------------------------------------------------------------- #
# Diagnoser
# --------------------------------------------------------------------------- #


GLOBAL_TARGET = "*|*|*"  # key of the synthetic target of a global diagnosis (every actionable signature)


@dataclass
class Diagnosis:
    target_module: str
    target_signature: Signature
    ranked: list[Signature]
    evidence: list[dict[str, Any]]
    excluded_modules: list[str]
    rationale: str
    # The loop diagnoses every actionable signature (``diagnose_global``). ``diagnose`` still
    # builds one target; the round does not call it.
    scope: str = "single"
    module_counts: dict[str, int] = field(default_factory=dict)  # actionable failures per module (weighted)
    weights: dict[str, float] = field(default_factory=dict)  # signature key -> weighted count

    def to_json(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "target_module": self.target_module,
            "target_signature": _sig_json(self.target_signature),
            "ranked": [{**_sig_json(s), "weight": self.weights.get(s.key)} for s in self.ranked],
            "module_counts": self.module_counts,
            "excluded_modules": self.excluded_modules,
            "rationale": self.rationale,
            "evidence": self.evidence,
        }


def _resolve_exclusions(obs: Observation, exclude_modules: list[str] | None) -> list[str]:
    if exclude_modules is None:
        # a scripted or oracle frontend does not read policy text; a live frontend does
        scripted = all(p == "oracle" or (p in PROFILES and PROFILES[p].brain == "scripted") for p in obs.profiles)
        exclude_modules = ["policy"] if scripted else []
    # "frontend" is the perception pseudo-module (frontend_perception): never a patch target
    if "frontend" not in exclude_modules:
        exclude_modules = [*exclude_modules, "frontend"]
    return exclude_modules


def actionable_signatures(obs: Observation, exclude_modules: list[str]) -> tuple[dict[str, Signature], dict[str, float]]:
    """Every actionable signature merged over profiles, with its weight. Signatures present
    under the *perfect* profile (harness bugs) weigh 2x those seen only under noisy profiles.
    Declared frontend ceilings (``obs.ceilings``) stay in the objective, but they are left out of
    this ranking so a round is not spent on a signature the loop has already failed to move."""
    weights: dict[str, float] = {}
    sigs: dict[str, Signature] = {}
    for prof, outs in obs.outcomes.items():
        w = 2.0 if prof == "perfect" else 1.0
        for s in signatures(outs, top_k=50, exclude_modules=exclude_modules):
            if s.key in obs.ceilings:
                continue
            weights[s.key] = weights.get(s.key, 0.0) + w * s.count
            if s.key in sigs:
                sigs[s.key].count += s.count
                sigs[s.key].families.update(s.families)
                for e in s.examples:
                    if e not in sigs[s.key].examples and len(sigs[s.key].examples) < 12:
                        sigs[s.key].examples.append(e)
            else:
                sigs[s.key] = s
    return sigs, weights


def diagnose(obs: Observation, *, exclude_modules: list[str] | None = None, max_evidence: int = 6, avoid_signatures: set[str] | None = None, min_fine_count: int = 6, module_override: dict[str, str] | None = None) -> Diagnosis | None:
    """Pick the dominant actionable signature. Priority: signatures present
    under the *perfect* profile (harness bugs) weigh 2x those seen only under
    noisy profiles (robustness).

    ``module_override`` (cause -> module) re-attributes a cause to another module for the
    *target module* only; signature keys keep the deterministic cause->module map so gate A
    counts the same thing before and after (used when the locked Assist module is unlocked:
    ``missed_delegation`` -> ``assist`` once ``policy`` is spent)."""
    exclude_modules = _resolve_exclusions(obs, exclude_modules)
    sigs, weights = actionable_signatures(obs, exclude_modules)
    if not sigs:
        return None
    ranked = sorted(sigs.values(), key=lambda s: -weights[s.key])
    avoid = avoid_signatures or set()
    target = next((s for s in ranked if s.key not in avoid), ranked[0])
    # coarse fallback: when the top signature is fragmented over dynamics (small live pools),
    # target the whole cause|module cluster so gate A counts something stable
    coarse: dict[str, Signature] = {}
    coarse_w: dict[str, float] = {}
    for s in sigs.values():
        ck = f"{s.cause}|{s.module}|*"
        c = coarse.setdefault(ck, Signature(s.cause, s.module, "*"))
        c.count += s.count
        c.families.update(s.families)
        for e in s.examples:
            if e not in c.examples and len(c.examples) < 12:
                c.examples.append(e)
        coarse_w[ck] = coarse_w.get(ck, 0.0) + weights[s.key]
    ck = f"{target.cause}|{target.module}|*"
    if target.count < min_fine_count and coarse[ck].count >= 2 * target.count and ck not in avoid:
        target = coarse[ck]
        weights[ck] = coarse_w[ck]
        ranked = [target] + ranked
    evidence = _evidence_pack(obs, target, max_evidence)
    rationale = (
        f"Dominant actionable signature {target.key} (weighted count {weights[target.key]:.0f}"
        + ("; coarse target: the fine signatures of this cause|module are fragmented over dynamics" if target.dynamic == "*" else "")
        + f"); attributed to module '{target.module}' by the deterministic cause->module map with trace evidence. "
        f"Excluded modules under scripted frontends: {exclude_modules}."
    )
    target_module = target.module
    if module_override and target.cause in module_override:
        target_module = module_override[target.cause]
        rationale += f" Target module re-attributed {target.module} -> {target_module}."
    module_counts: dict[str, int] = {}
    for s in sigs.values():
        module_counts[s.module] = module_counts.get(s.module, 0) + s.count
    return Diagnosis(target_module=target_module, target_signature=target, ranked=ranked[:10], evidence=evidence, excluded_modules=exclude_modules, rationale=rationale, scope="single", module_counts=module_counts, weights=weights)


def diagnose_global(obs: Observation, *, exclude_modules: list[str] | None = None, evidence_per_signature: int = 2, max_evidence: int = 14, module_override: dict[str, str] | None = None) -> Diagnosis | None:
    """Every actionable signature, ranked, with a few traces each.

    ``target_signature`` is the synthetic ``*|*|*`` (count = all actionable
    failures). ``target_module`` is the module carrying the most weighted
    failures, a default primary for a candidate that does not name one. Gate A
    judges the paired flips and the per-cause regressions.
    """
    exclude_modules = _resolve_exclusions(obs, exclude_modules)
    sigs, weights = actionable_signatures(obs, exclude_modules)
    if not sigs:
        return None
    ranked = sorted(sigs.values(), key=lambda s: (-weights[s.key], s.key))
    module_w: dict[str, float] = {}
    module_counts: dict[str, int] = {}
    for s in sigs.values():
        m = module_override.get(s.cause, s.module) if module_override else s.module
        module_w[m] = module_w.get(m, 0.0) + weights[s.key]
        module_counts[m] = module_counts.get(m, 0) + s.count
    primary = max(module_w, key=lambda m: (module_w[m], m))
    total = Signature("*", "*", "*")
    for s in ranked:
        total.count += s.count
        total.families.update(s.families)
        for e in s.examples:
            if e not in total.examples and len(total.examples) < 12:
                total.examples.append(e)
    weights[GLOBAL_TARGET] = sum(weights[s.key] for s in ranked)
    # evidence: a couple of traces per signature, most-weighted signatures first, tagged
    evidence: list[dict[str, Any]] = []
    for s in ranked:
        if len(evidence) >= max_evidence:
            break
        for e in _evidence_pack(obs, s, min(evidence_per_signature, max_evidence - len(evidence))):
            evidence.append({"signature": s.key, **e})
    by_module = ", ".join(f"{m}={module_counts[m]}" for m in sorted(module_counts, key=lambda m: -module_w[m]))
    rationale = (
        f"Global diagnosis: {total.count} actionable failing scenario-runs over {len(ranked)} signatures "
        f"(per module: {by_module}). No single target: fix as many signatures as one coherent change set can; "
        f"gate A judges the whole objective (must rise) and per-cause regressions. Default primary module "
        f"'{primary}' (most weighted failures). Excluded modules: {exclude_modules}."
    )
    return Diagnosis(target_module=primary, target_signature=total, ranked=ranked, evidence=evidence, excluded_modules=exclude_modules, rationale=rationale, scope="global", module_counts=module_counts, weights=weights)


def _evidence_pack(obs: Observation, sig: Signature, k: int) -> list[dict[str, Any]]:
    """Compact, module-focused excerpts of failing traces."""
    pack: list[dict[str, Any]] = []
    for prof, runs in obs.runs.items():
        for r in runs:
            if len(pack) >= k:
                break
            o = r.outcome
            if o.terminal_cause != sig.cause or o.module != sig.module or o.scenario_id not in sig.examples:
                continue
            if sig.dynamic != "*" and (o.dynamics[0] if o.dynamics else "single") != sig.dynamic:
                continue
            rows = r.trace_rows
            # Streamed fragments carry nothing the terminal row lacks. The terminal
            # ``agent_handoff`` row has the full call; the last ``agent_transcript`` has the full sentence.
            excerpt = [
                _row_brief(row)
                for row in rows
                if row["stream"] in ("sim", "frontend", "task", "command")
                and row["kind"] not in ("configure", "scenario", "transition", "user_transcript", "audio_delta", "agent_handoff_partial", "agent_response_done")
                and not (row["kind"] == "agent_transcript" and row.get("final") is False)  # live adapters stream partials
                or (row["stream"] == "module" and row.get("module") == sig.module)
                # every judgment a module asked of the decision model: what it was shown, what
                # came back, whether the gate kept it and where the final value came from
                or (row["stream"] == "jev" and row["kind"] == "decision")
            ]
            excerpt = _collapse_transcripts(excerpt)
            pack.append(
                {
                    "scenario_id": o.scenario_id,
                    "profile": prof,
                    "seed": r.seed,
                    "family": o.family,
                    "dynamics": o.dynamics,
                    "terminal_cause": o.terminal_cause,
                    "tasks": [t.model_dump(exclude_none=True) for t in o.tasks],
                    "controls_honored": o.controls_honored,
                    "trace_excerpt": excerpt[:80],
                }
            )
    return pack


def _collapse_transcripts(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Live adapters emit one ``agent_transcript`` per token with the growing sentence and no
    ``final`` flag: keep only the last of each consecutive run (the full sentence)."""
    out: list[dict[str, Any]] = []
    for row in rows:
        if out and row.get("kind") == "agent_transcript" and out[-1].get("kind") == "agent_transcript" and str(row.get("text", "")).startswith(str(out[-1].get("text", ""))[:20]):
            out[-1] = row
        else:
            out.append(row)
    return out


def _row_brief(row: dict[str, Any]) -> dict[str, Any]:
    keep = {"t_ms", "stream", "kind", "module", "text", "reason", "task_id", "version", "waited_ms", "control", "valid", "repairs", "relation", "verdict", "origin", "intent", "status"}
    if row.get("stream") == "jev":
        keep = keep | {"decision", "state", "value", "choice", "confidence", "kept", "source", "digest", "call_id"}
    out = {k: v for k, v in row.items() if k in keep and v not in ("", None, [])}
    if isinstance(out.get("state"), str):
        out["state"] = out["state"][:240]
    if "payload" in row and isinstance(row["payload"], dict):
        p = row["payload"]
        out["payload"] = {k: (v[:120] if isinstance(v, str) else v) for k, v in p.items() if k in ("status", "note", "say", "spoken_answer", "task_id")}
    if "handoff" in row and isinstance(row["handoff"], dict):
        out["handoff"] = {k: row["handoff"].get(k) for k in ("name", "arguments", "channel")}
    if isinstance(out.get("text"), str):
        out["text"] = out["text"][:140]
    return out
