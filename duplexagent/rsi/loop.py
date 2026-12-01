"""One Duplex-Harness-RSI round.

    init      development, protection, and sealed sets, and genome g0, into the repair archive
    round     observe -> diagnose -> edit -> development gate -> protection gate
              -> retain or keep the incumbent -> fresh variants -> archive summary

Every artefact is on disk. ``DirectoryEditor`` lets a human or an external coding agent
supply the candidates between two invocations: the first writes ``request.md`` and ends
without candidates, the second (``duplexagent rsi round --editor directory --round N``)
reads the ``patch.json`` files placed under ``rounds/rNNN/candidates/<id>/``.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from duplexagent.harness import DEFAULT_GENOME
from duplexagent.rsi.repair_archive import RepairArchive
from duplexagent.rsi.gate import GateConfig, GateVerdict, execute, gate_a, gate_a_global, gate_b
from duplexagent.rsi.levels import InfraError
from duplexagent.rsi.observe import Observation, diagnose, diagnose_global, observe
from duplexagent.rsi.harness_editor import EditorContext, HarnessEditor
from duplexagent.sim.generate.directed import generate_directed, probe_actionability
from duplexagent.sim.generate.seed import generate_seed_pool
from duplexagent.sim.scenario import Scenario

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


@dataclass
class RoundConfig:
    # where the genome is observed (rsi.levels): "sim" needs no keys; "live" runs the real
    # speech frontend and backend. ``decider`` picks the decision engine of a sim round.
    level: str = "sim"
    decider: str = "lexical"
    cassette: str | None = None
    profiles: list[str] = field(default_factory=lambda: ["perfect", "noisy"])
    seeds: list[int] = field(default_factory=lambda: [0, 1])
    n_candidates: int = 3
    max_refine_attempts: int = 2  # rollback-and-refine loops after gate-A failures
    # per-round quota of *new* scenarios around the round's failures (0: none). Curated rounds
    # (pool_size) draw them into the round pool and archive them under the round; uncurated
    # rounds append them to pools/dev.jsonl, so the next round's objective is on a larger pool.
    directed_budget: int = 30
    gate: GateConfig = field(default_factory=GateConfig)
    protect_profiles: list[str] | None = None  # default: same as profiles
    protect_seeds: list[int] | None = None  # default: seeds + 100 (never the dev seeds)
    avoid_repeat_target: bool = True
    # curated round pool (None: the whole dev split every round, no curator)
    pool_size: int | None = None
    core_share: float = 0.4  # share of the pool that is the fixed core (identical every round)
    curator: str = "llm"  # llm | default
    curator_model: str | None = None
    protect_size: int | None = None  # gate-B protect subset (None: the default)
    # Every actionable signature is diagnosed and shown, with its traces and the surfaces of
    # every failing module. Gate A is paired wins > losses, and no cause may regress past
    # tolerance. Ceilings, stuck signatures, curator rotation, union rejection and ASSIST_UNLOCK
    # keep a round from spending itself on one signature.
    scope: str = "global"


def init_archive(root: Path, *, per_cell: int = 2, seed: int = 20260915, genome_src: Path | None = None, pools_dir: Path | None = None) -> RepairArchive:
    """Create pools and install g0. Idempotent for an existing archive.

    ``pools_dir`` (bank pools ``{dev,protect,sealed}.jsonl``) replaces the seed
    generator: the archive then works on the LLM-written bank."""
    ar = RepairArchive(root)
    if not ar.load_pool("dev"):
        if pools_dir is not None:
            from duplexagent.sim.scenario import load_scenarios

            for split in ("dev", "protect", "sealed"):
                p = Path(pools_dir) / f"{split}.jsonl"
                ar.save_pool(split, load_scenarios(p) if p.exists() else [])
            ar.write_json(ar.root / "pools" / "SOURCE.json", {"pools_dir": str(pools_dir)})
        else:
            pool = generate_seed_pool(seed=seed, per_cell=per_cell)
            by_split: dict[str, list[Scenario]] = {"dev": [], "protect": [], "sealed": []}
            for sc in pool:
                by_split.setdefault(sc.split if sc.split != "unassigned" else "dev", []).append(sc)
            for split, scs in by_split.items():
                ar.save_pool(split, scs)
    if ar.current_genome() is None:
        ar.install_genome(genome_src or DEFAULT_GENOME, "g0", parent=None, description="seed genome")
    ar.write_visible_index()
    return ar


async def run_round(ar: RepairArchive, proposer: HarnessEditor, cfg: RoundConfig, *, round_no: int | None = None) -> dict[str, Any]:
    n = round_no or ar.next_round()
    rd = ar.round_dir(n)
    # locked modules: rule ASSIST_UNLOCK may install a new HEAD (assist surface declared) before the round starts
    from duplexagent.rsi.locks import check_assist_lock

    lock = check_assist_lock(ar, round_no=n)
    genome_v = ar.current_genome()
    assert genome_v is not None
    gdir = ar.genome_dir(genome_v)
    from duplexagent.rsi.levels import Level, current_level, protect_subset, set_level
    from duplexagent.rsi.levels import pool_filter as live_pool_filter

    lvl = current_level()
    if (lvl.name, lvl.decider, lvl.cassette) != (cfg.level, cfg.decider, cfg.cassette):
        lvl = set_level(Level(cfg.level, cfg.decider, cfg.cassette))  # a kept level keeps its decision cache across rounds
    dev_all, dropped = live_pool_filter(ar.load_pool("dev"))
    protect = protect_subset(live_pool_filter(ar.load_pool("protect"))[0], cfg.protect_size)
    summary: dict[str, Any] = {"round": n, "genome": genome_v, **lvl.describe(), "n_dev": len(dev_all), "n_protect": len(protect), "excluded_families": dropped, "locks": {"assist": lock.to_json()}}

    # ceilings / stuck signatures (rsi.ceilings): declared from the experience *before* the round so
    # the curator does not manufacture variants of them and the diagnoser does not rank them
    from duplexagent.rsi import ceilings as _ceil

    active_ceilings = _ceil.detect(ar, round_no=n)
    ceiling_keys, stuck_keys = _ceil.ceiling_keys(active_ceilings), _ceil.stuck_keys(active_ceilings)
    summary["ceilings"] = sorted(ceiling_keys)
    summary["stuck"] = sorted(stuck_keys)

    # 0. curate the round pool: fixed core + weighted sample + bounded new items (constant cost per round)
    if cfg.pool_size:
        from duplexagent.rsi.exam_planner import ExamPlanner, core_ids, curation_md, new_items_for_plan, sample_round_pool

        n_core = int(cfg.pool_size * cfg.core_share)
        n_new = min(cfg.directed_budget, max(0, cfg.pool_size - n_core))
        core = core_ids(dev_all, n_core)
        from duplexagent.rsi.levels import actionable_modules

        ACTIONABLE_MODULES = actionable_modules()
        plan = ExamPlanner(mode=cfg.curator, model=cfg.curator_model).plan(ar, round_no=n, dev=dev_all, n_pool=cfg.pool_size, n_core=n_core, n_new=n_new, actionable_modules=ACTIONABLE_MODULES, ceilings=active_ceilings)
        # new items come from last round's failing outcomes (directed operators bounded by the plan);
        # round 1 has none, so the weighted sample fills the pool instead (constant pool size)
        prev_obs = ar.read_json(ar.round_dir(n - 1) / "observe.json") if n > 1 else None
        prev_outs: list[Any] = []
        if prev_obs:
            from duplexagent.sim.scorer import Outcome

            for outs in (prev_obs.get("outcomes") or {}).values():
                prev_outs += [Outcome.model_validate(o) for o in outs]
        new_items = new_items_for_plan(plan, prev_outs, dev_all, round_no=n, known_hashes=ar.known_hashes() | {s.content_hash() for s in dev_all}, blocked=set(active_ceilings)) if prev_outs else []
        # the directed operators (sibling_dynamic etc.) can compose a scenario the level cannot realise
        # (e.g. a backend_failure sibling for a real backend); hold them to the same filter as the pool
        new_items, dropped_new = live_pool_filter(new_items)
        if dropped_new:
            summary["excluded_new_items"] = dropped_new
        plan.n_new = len(new_items)
        dev = sample_round_pool(dev_all, plan, seed=n, core=core) + new_items
        ar.save_pool_to(rd / "pool.jsonl", dev)
        ar.save_pool_to(rd / "new_items.jsonl", new_items)
        (rd / "curation.md").write_text(curation_md(plan, dev, new_items, core), encoding="utf-8")
        ar.write_json(rd / "curation.json", plan.to_json())  # again: n_new and dropped_items are known only now
        summary.update({"n_pool": len(dev), "n_core": len(core), "n_new": len(new_items), "curator": plan.source})
        core_set = set(core)
    else:
        dev = dev_all
        core_set = {s.scenario_id for s in dev if s.provenance.generator in ("seed", "bank")}

    # 1. observe. A baseline the infrastructure lost is not a
    #    baseline: the observation is repeated once, then the round is abandoned (ledger row
    #    ``infra_error``, no diagnosis, no experience) rather than diagnosed on noise.
    from duplexagent.rsi.levels import execute_at, observe_reliably

    try:
        obs = await observe_reliably(gdir, dev, pool_name="dev", profiles=cfg.profiles, seeds=cfg.seeds, trace_dir=rd / "traces", max_error_rate=cfg.gate.max_error_rate, keep_runs=True)
    except InfraError as exc:
        summary["verdict"] = "infra_error"
        summary["error"] = str(exc)
        ar.ledger_append({"round": n, "genome": genome_v, "scope": cfg.scope, "verdict": "infra_error", "error": str(exc)[:400]})
        ar.write_json(rd / "summary.json", summary)
        (rd / "summary.md").write_text(f"# Round {n} on {genome_v}\n\nVerdict: **infra_error**\n\n{exc}\n", encoding="utf-8")
        return summary
    obs.ceilings = set(ceiling_keys)
    ar.write_json(rd / "observe.json", obs.to_json())
    if obs.n_errors():
        summary["baseline_errors"] = obs.n_errors()
    summary["objective_before"] = obs.objective()
    if ceiling_keys:
        summary["objective_before_raw"] = obs.objective_raw()
    # comparable across rounds: the fixed core (curated) or the seed/bank scenarios (uncurated)
    seed_ids = core_set
    summary["objective_seed_before"] = _objective_subset(obs, seed_ids)
    if ar.quality(genome_v) is None:
        # first measurement of this version (the seed genome, or a rolled-back one): record it so
        # every version in genomes/ carries the metrics it was judged by
        ar.write_quality(genome_v, {"version": genome_v, "parent": json.loads((gdir / "manifest.json").read_text(encoding="utf-8")).get("parent"), "round": n, "measured": "baseline observation of this round", "objective_dev_after": obs.objective(), "objective_core_after": summary["objective_seed_before"], "level": _level_tag(lvl), "causes_after": {p: dict(m.get("causes", {})) for p, m in obs.metrics.items()}, "profiles": list(cfg.profiles), "n_pool": len(dev)})

    # 2. diagnose. Unlocked and usable Assist re-attributes missed_delegation from policy.
    module_override = {"missed_delegation": "assist"} if (lock.unlocked and lock.usable) else None
    avoid: set[str] = set()
    if cfg.avoid_repeat_target and cfg.scope != "global":  # a global round has no target to avoid
        from duplexagent.rsi.locks import exhausted_targets

        ledger = ar.ledger()
        prev = [row for row in ledger[-6:] if row.get("target")]
        if prev and prev[-1].get("verdict") in ("rollback", "no_gate_a_pass"):
            avoid.add(prev[-1]["target"])
        # targets that failed three rounds stay off the table until one is retained
        exhausted = exhausted_targets(ledger)
        avoid |= set(exhausted)
        summary["exhausted_targets"] = exhausted
        if module_override is not None:
            # the assist attribution of missed_delegation has not been tried: let the diagnoser pick it
            avoid = {t for t in avoid if not (str(t).startswith("missed_delegation|") and not any(r.get("module") == "assist" and r.get("target") == t for r in ledger))}
    summary["avoided_targets"] = sorted(avoid)
    from duplexagent.rsi.levels import actionable_modules

    allowed = set(actionable_modules())
    level_exclude = [m for m in ("policy", "intake", "hold", "worker", "deliver", "memory", "assist", "frontend") if m not in allowed]
    if cfg.scope == "global":
        diag = diagnose_global(obs, exclude_modules=level_exclude, module_override=module_override)
    else:
        diag = diagnose(obs, exclude_modules=level_exclude, avoid_signatures=avoid, module_override=module_override)
    summary["scope"] = cfg.scope
    if diag is None:
        summary["verdict"] = "no_failures"
        ar.ledger_append({"round": n, "genome": genome_v, "verdict": "no_failures", "objective_before": obs.objective()})
        _write_summary(ar, rd, summary, obs, None, [])
        return summary
    ar.write_json(rd / "diagnose.json", diag.to_json())
    summary["target"] = diag.target_signature.key
    summary["module"] = diag.target_module

    # 3-5. propose -> execute -> gate A, with rollback-and-refine
    attempts: list[dict[str, Any]] = []
    passers: list[tuple[Any, Path, Observation, GateVerdict]] = []
    winner: tuple[Any, Path, Observation] | None = None
    feedback: list[dict[str, Any]] = []
    seen_ops: set[str] = set()
    used_ids: set[str] = set()
    for attempt in range(cfg.max_refine_attempts + 1):
        pctx = EditorContext(round_no=n, archive=ar, genome_dir=gdir, observation=obs, diagnosis=diag, n_candidates=cfg.n_candidates, feedback=feedback or None)
        cands = await proposer.propose(pctx)
        # a stateless proposer may repeat itself; identical patches are not re-evaluated
        fresh = []
        for patch in cands:
            key = json.dumps([o.model_dump() for o in patch.ops], sort_keys=True)
            if key in seen_ops:
                continue
            seen_ops.add(key)
            if attempt > 0 and not patch.candidate_id.endswith(f"a{attempt}"):
                patch.candidate_id = f"{patch.candidate_id}-a{attempt}"
            # the id names the candidate's directory: an editor-chosen id must not escape
            # rounds/rNNN/candidates/ or overwrite another candidate of the round
            k = len(used_ids)
            while not _SAFE_ID.match(patch.candidate_id) or patch.candidate_id in used_ids:
                k += 1
                patch.candidate_id = f"r{n:03d}-x{k}"
            used_ids.add(patch.candidate_id)
            fresh.append(patch)
        # a candidate that is the union of two others (identical bytes on every shared file)
        # is not a distinct hypothesis: it costs a full run and compounds both regressions.
        # It is dropped with feedback. Candidates must differ in mechanism (EDITOR.md).
        unions = _union_candidates(fresh)
        for patch in unions:
            attempts.append({"attempt": attempt, "candidate": patch.candidate_id, "error": "union_of_other_candidates"})
            feedback.append({"candidate": patch.candidate_id, "gate_a": "NOT_RUN", "reasons": ["rejected before evaluation: this candidate is the union of two other candidates of this batch (identical content on every shared file). Each candidate must test a distinct hypothesis; do not submit c1+c2 as c3."]})
            ar.experience_append({"round": n, "genome": genome_v, "scope": cfg.scope, "candidate": patch.candidate_id, "module": patch.module, "target": diag.target_signature.key, "addresses": patch.addresses, "proposer": patch.proposer, "change_summary": patch.change_summary[:300], "verdict": "union_rejected"})
        fresh = [p for p in fresh if p not in unions]
        if not fresh:
            perr = rd / "proposer_error.txt"
            attempts.append({"attempt": attempt, "error": "no_new_candidates", **({"reasons": [perr.read_text(encoding="utf-8")[:300]]} if perr.exists() else {})})
            break
        for patch in fresh:
            cdir = rd / "candidates" / patch.candidate_id
            cdir.mkdir(parents=True, exist_ok=True)
            (cdir / "patch.json").write_text(patch.model_dump_json(indent=2), encoding="utf-8")
            (cdir / "rationale.md").write_text(_rationale_md(patch), encoding="utf-8")
            ex = await execute_at(patch, gdir, cdir, dev, profiles=cfg.profiles, seeds=cfg.seeds, max_error_rate=cfg.gate.max_error_rate)
            ar.write_json(cdir / "execute.json", ex.to_json())
            exp_row = {"round": n, "genome": genome_v, "scope": cfg.scope, "candidate": patch.candidate_id, "module": patch.module, "modules": ex.validation.modules, "target": diag.target_signature.key, "addresses": patch.addresses, "proposer": patch.proposer, "hypothesis": patch.hypothesis[:300], "change_summary": patch.change_summary[:300], "touched": ex.validation.touched, "dir": str(cdir.relative_to(ar.root)), "objective_before": obs.objective()}
            if ex.observation is None:
                infra = str(ex.error or "").startswith("infra_error")
                verdict = {"passed": False, "reasons": [ex.error or "validation_failed"] + ex.validation.errors, **({"infra": True} if infra else {})}
                ar.write_json(cdir / "gateA.json", verdict)
                attempts.append({"attempt": attempt, "candidate": patch.candidate_id, "gate_a": False, "reasons": verdict["reasons"]})
                # an infrastructure loss is not feedback about the patch: the proposer is not told
                # it "failed", and the experience row says the candidate was never judged
                if not infra:
                    feedback.append({"candidate": patch.candidate_id, "gate_a": "FAIL", "reasons": verdict["reasons"]})
                ar.experience_append({**exp_row, "verdict": "invalid_infra" if infra else "invalid", "reasons": verdict["reasons"]})
                continue
            ex.observation.ceilings = set(ceiling_keys)
            if cfg.scope == "global":
                ga = gate_a_global(obs, ex.observation, cfg.gate, addresses=patch.addresses or None)
            else:
                ga = gate_a(obs, ex.observation, diag.target_signature.key, cfg.gate)
            ar.write_json(cdir / "gateA.json", ga.to_json())
            attempts.append({"attempt": attempt, "candidate": patch.candidate_id, "gate_a": ga.passed, "reasons": ga.reasons, "objective": ex.observation.objective(), **{k: v for k, v in ga.detail.items() if k != "signatures"}})
            # the refine loop's feedback: in global scope the per-signature deltas are the point
            fb_detail = {k: v for k, v in ga.detail.items() if k != "signatures"} if cfg.scope != "global" else ga.detail
            feedback.append({"candidate": patch.candidate_id, "gate_a": "PASS" if ga.passed else "FAIL", "reasons": ga.reasons, "modules": ex.validation.modules, "detail": fb_detail})
            ar.experience_append({**exp_row, "verdict": "gateA_pass" if ga.passed else "gateA_fail", "reasons": ga.reasons, "objective_after": ex.observation.objective(), "target_before": ga.detail.get("target_before"), "target_after": ga.detail.get("target_after"), "regressions": ga.detail.get("regressions"), "improved": ga.detail.get("improved"), "regressed": ga.detail.get("regressed"), "moved": ga.detail.get("moved"), "addressed_delta": ga.detail.get("addressed_delta"), "paired": ga.detail.get("paired"), "errors": ex.observation.n_errors()})
            if ga.passed:
                passers.append((patch, ex.genome_dir, ex.observation, ga))
        if passers:
            break
    summary["attempts"] = attempts

    # 6. rank gate-A passers, gate B (sealed) and retain / rollback
    #    Ranking: objective, then how much of the target is left, then total failures. Candidates that
    #    are *exactly* tied on the dev pool are separated on the sealed protect pool rather than by
    #    proposal order: a shallow fix that games the target tends to tie a real fix on dev and lose
    #    on scenarios it never saw.
    def _rank(entry):
        _p, _d, o, ga = entry
        fails = sum(n for m in o.metrics.values() for c, n in m.get("causes", {}).items() if c != "none")
        # paired levels: the paired net (same scenarios both sides) ranks before the unpaired objective
        net = -(ga.detail.get("paired") or {}).get("net", 0) if cfg.gate.paired else 0
        return (net, -o.objective(), ga.detail.get("target_after", 0), fails)

    passers.sort(key=_rank)
    if not passers:
        summary["verdict"] = "no_gate_a_pass"
        ar.ledger_append({"round": n, "genome": genome_v, "scope": cfg.scope, "module": diag.target_module, "target": diag.target_signature.key, "verdict": "no_gate_a_pass", "objective_before": obs.objective(), "attempts": len(attempts)})
        ar.write_experience_index()
    else:
        pprof = cfg.protect_profiles or cfg.profiles
        pseeds = cfg.protect_seeds or [s + 100 for s in cfg.seeds]
        from duplexagent.rsi.levels import gate_b_at

        best_obj = passers[0][2].objective()
        if cfg.gate.paired:
            best_net = (passers[0][3].detail.get("paired") or {}).get("net", 0)
            tied = [e for e in passers if (e[3].detail.get("paired") or {}).get("net", 0) == best_net]
        else:
            tied = [e for e in passers if abs(e[2].objective() - best_obj) < 1e-9]
        gate_b_results: list[tuple[Any, GateVerdict]] = []
        for patch_i, cand_dir_i, _obs_i, _ga_i in tied:
            try:
                gb_i = await gate_b_at(gdir, cand_dir_i, protect, profiles=pprof, seeds=pseeds, cfg=cfg.gate, sealed_dir=rd / "_sealed" / patch_i.candidate_id, ceilings=set(ceiling_keys))
            except InfraError as exc:
                # the sealed run itself was lost to the infrastructure: the candidate is neither
                # retained nor recorded as a failure; the round ends as infra_error (re-run it)
                summary["verdict"] = "infra_error"
                summary["error"] = f"gate_b:{exc}"
                summary["candidate"] = patch_i.candidate_id
                summary["attempts"] = attempts
                ar.ledger_append({"round": n, "genome": genome_v, "scope": cfg.scope, "candidate": patch_i.candidate_id, "module": patch_i.module, "target": diag.target_signature.key, "gate_a": True, "verdict": "infra_error", "error": str(exc)[:400], "objective_before": obs.objective()})
                ar.experience_append({"round": n, "genome": genome_v, "candidate": patch_i.candidate_id, "module": patch_i.module, "target": diag.target_signature.key, "proposer": patch_i.proposer, "change_summary": patch_i.change_summary[:300], "verdict": "gateB_infra", "objective_before": obs.objective(), "objective_after": _obs_i.objective()})
                _write_summary(ar, rd, summary, obs, diag, attempts)
                ar.write_experience_index()
                ar.write_visible_index()
                return summary
            except Exception as exc:  # noqa: BLE001 - live levels depend on external servers; an error is a FAIL, not a crash
                gb_i = GateVerdict(passed=False, reasons=[f"gate_b_error:{type(exc).__name__}:{str(exc)[:300]}"], detail={})
                summary["gate_b_error"] = gb_i.reasons[0]
            gate_b_results.append((patch_i, gb_i))
        # choose: a PASS beats a FAIL; among PASSes the higher sealed objective; then dev ranking order
        order = sorted(range(len(tied)), key=lambda i: (not gate_b_results[i][1].passed, -(gate_b_results[i][1].detail.get("protect_objective") or 0.0), i))
        chosen = order[0]
        patch, cand_dir, cand_obs, _ = tied[chosen]
        winner = (patch, cand_dir, cand_obs)
        gb = gate_b_results[chosen][1]
        if len(tied) > 1:
            summary["tie_break"] = {"tied": [e[0].candidate_id for e in tied], "chosen": patch.candidate_id, "gate_b": {p.candidate_id: ("PASS" if v.passed else "FAIL") for p, v in gate_b_results}}
            for i, (p_i, v_i) in enumerate(gate_b_results):
                if i != chosen:
                    ar.experience_append({"round": n, "genome": genome_v, "candidate": p_i.candidate_id, "module": p_i.module, "target": diag.target_signature.key, "proposer": p_i.proposer, "change_summary": p_i.change_summary[:300], "verdict": "tie_lost", "gate_b": "PASS" if v_i.passed else "FAIL", "objective_before": obs.objective(), "objective_after": best_obj})
        ar.write_json(rd / "gateB.json", {"candidate": patch.candidate_id, "verdict": "PASS" if gb.passed else "FAIL", **({"tie_break": summary["tie_break"]} if "tie_break" in summary else {}), **({"error": summary["gate_b_error"]} if "gate_b_error" in summary else {})})
        summary["gate_b"] = "PASS" if gb.passed else "FAIL"
        summary["candidate"] = patch.candidate_id
        summary["objective_after"] = cand_obs.objective()
        summary["objective_seed_after"] = _objective_subset(cand_obs, seed_ids)
        mods = json.loads((cand_dir / "manifest.json").read_text(encoding="utf-8")).get("candidate_modules", [patch.module])
        if gb.passed:
            new_v = ar.next_version()
            quality = {
                "round": n,
                "scope": cfg.scope,
                "candidate": patch.candidate_id,
                "modules": mods,
                "target": diag.target_signature.key,
                "addresses": patch.addresses,
                "objective_dev_before": obs.objective(),
                "objective_dev_after": cand_obs.objective(),
                "objective_core_before": summary["objective_seed_before"],
                "objective_core_after": summary["objective_seed_after"],
                "gate_b": "PASS",
                "level": _level_tag(lvl),
                "causes_before": {p: dict(m.get("causes", {})) for p, m in obs.metrics.items()},
                "causes_after": {p: dict(m.get("causes", {})) for p, m in cand_obs.metrics.items()},
                "profiles": list(cfg.profiles),
                "n_pool": len(dev),
                "diff": str((cand_dir.parent / "diff.md").relative_to(ar.root)),
                "rationale": str((cand_dir.parent / "rationale.md").relative_to(ar.root)),
            }
            ar.install_genome(cand_dir, new_v, parent=genome_v, description=f"r{n:03d} {patch.candidate_id} [{'+'.join(mods)}] {patch.change_summary[:120]}", quality=quality)
            summary["verdict"] = "retained"
            summary["new_genome"] = new_v
        else:
            summary["verdict"] = "rollback"
        ar.ledger_append({"round": n, "genome": genome_v, "scope": cfg.scope, "candidate": patch.candidate_id, "module": patch.module, "modules": mods, "target": diag.target_signature.key, "addresses": patch.addresses, "gate_a": True, "gate_b": summary["gate_b"], "verdict": summary["verdict"], "new_genome": summary.get("new_genome"), "objective_before": obs.objective(), "objective_after": cand_obs.objective()})
        ar.experience_append({"round": n, "genome": genome_v, "candidate": patch.candidate_id, "module": patch.module, "modules": mods, "target": diag.target_signature.key, "proposer": patch.proposer, "change_summary": patch.change_summary[:300], "dir": str(cand_dir.parent.relative_to(ar.root)), "verdict": summary["verdict"], "gate_b": summary["gate_b"], "objective_before": obs.objective(), "objective_after": cand_obs.objective(), "new_genome": summary.get("new_genome")})

    # 7. scenario-RSI
    if cfg.pool_size:
        # curated mode: new items were drawn *into this round's pool* (step 0) and stay archived under
        # the round; the curator sees what happened to the cells it emphasised next round
        from duplexagent.rsi.exam_planner import ExamPlan, plan_outcome

        plan_j = ar.read_json(rd / "curation.json")
        after_obs = winner[2] if winner is not None else None
        ar.write_json(rd / "plan_outcome.json", plan_outcome(ExamPlan.from_json(plan_j) if plan_j else None, obs, after_obs))
        summary["directed_added"] = 0
    else:
        # legacy mode: directed generation appended to dev (the pool grows)
        eval_genome = ar.genome_dir(summary.get("new_genome", genome_v))
        from duplexagent.harness import load_harness
        from duplexagent.rsi.observe import PROFILES

        all_outs = [o for outs in obs.outcomes.values() for o in outs]
        batch = generate_directed(all_outs, dev, round_no=n, budget=cfg.directed_budget, known_hashes=ar.known_hashes(), exclude_modules=list(diag.excluded_modules))
        noisy = next((PROFILES[p] for p in cfg.profiles if p != "perfect"), None)
        batch = await probe_actionability(batch, load_harness(eval_genome), behavior=noisy)
        added = ar.append_pool("dev", batch.scenarios)
        ar.write_json(rd / "directed.json", {"generated": len(batch.scenarios), "added": added, "rejected": dict(batch.rejected), "per_signature": batch.per_signature, "ids": [s.scenario_id for s in batch.scenarios]})
        summary["directed_added"] = added

    _write_summary(ar, rd, summary, obs, diag, attempts)
    ar.write_experience_index()
    ar.write_visible_index()
    return summary


def _level_tag(lvl: Any) -> str:
    """``sim/lexical`` or ``live``: where a version's numbers were measured."""
    return f"{lvl.name}/{lvl.decider}" if lvl.name == "sim" else lvl.name


def _union_candidates(cands: list[Any]) -> list[Any]:
    """Candidates every op of which appears byte-identically in some *other* candidate of the
    batch, while strictly containing at least one of them (the c3 = c1 + c2 pattern). A candidate
    with one op of its own is not a union, however much it shares."""

    def ops_map(p) -> dict[str, str]:
        return {f"{o.path}#{o.decision}#{json.dumps(o.edit, sort_keys=True) if o.op == 'decision_edit' else ''}": json.dumps({"op": o.op, "content": o.content, "merge": o.merge, "decision": o.decision, "edit": o.edit}, sort_keys=True) for o in p.ops}

    maps = [(p, ops_map(p)) for p in cands]
    out = []
    for p, m in maps:
        others = [mq for q, mq in maps if q is not p and mq]
        if not m or not others:
            continue
        covered = all(any(mq.get(k) == v for mq in others) for k, v in m.items())
        contains = any(set(mq) < set(m) and all(m[k] == mq[k] for k in mq) for mq in others)
        if covered and contains:
            out.append(p)
    return out


def _objective_subset(obs: Observation, ids: set[str]) -> float | None:
    from duplexagent.rsi.observe import score
    from duplexagent.sim.scorer import aggregate

    vals = []
    for outs in obs.outcomes.values():
        sub = [o for o in outs if o.scenario_id in ids]
        if sub:
            vals.append(score(aggregate(sub)))
    return round(sum(vals) / len(vals), 4) if vals else None


def _rationale_md(patch) -> str:
    return "\n".join(
        [
            f"# {patch.candidate_id} ({patch.module}) - {patch.proposer}",
            "",
            f"**Target signature:** `{patch.target_signature}`",
            *(["**Addresses:** " + ", ".join(f"`{a}`" for a in patch.addresses)] if patch.addresses else []),
            "",
            "## Failure analysis",
            patch.failure_analysis,
            "",
            "## Hypothesis",
            patch.hypothesis,
            "",
            "## Change",
            patch.change_summary,
            "",
            "## Expected gain",
            patch.expected_gain,
            "",
            "## Risks",
            patch.risks,
            "",
            "## Ops",
            "\n".join(f"- {o.op} {o.path}" for o in patch.ops),
            "",
        ]
    )


def _write_summary(ar: RepairArchive, rd: Path, summary: dict[str, Any], obs: Observation, diag, attempts: list[dict[str, Any]]) -> None:
    lines = [f"# Round {summary['round']} on {summary['genome']}", "", f"Objective before: {summary.get('objective_before')}"]
    for prof, m in obs.metrics.items():
        lines.append(f"- {prof}: n={m.get('n')} clean={m.get('causes', {}).get('none', 0)} causes={ {k: v for k, v in m.get('causes', {}).items() if k != 'none'} }")
    if diag is not None and diag.scope == "global":
        lines += ["", f"Scope: **global** ({len(diag.ranked)} actionable signatures, {diag.target_signature.count} failing runs; default primary module `{diag.target_module}`)", "", diag.rationale, "", "## Actionable signatures", "| signature | count | weight |", "|---|---|---|"]
        lines += [f"| `{s.key}` | {s.count} | {diag.weights.get(s.key, s.count):.0f} |" for s in diag.ranked]
        lines += ["", "## Candidates"]
        for a in attempts:
            if a.get("error") and "candidate" not in a:
                lines.append(f"- attempt {a.get('attempt')}: no candidate ({a['error']}) {a.get('reasons', '')}")
                continue
            imp, reg = a.get("improved") or [], a.get("regressed") or []
            lines.append(f"- attempt {a.get('attempt')} {a.get('candidate', '')}: gateA={'PASS' if a.get('gate_a') else 'FAIL'} {a.get('reasons', '')} objective={a.get('objective', '')} failures={a.get('failures_before', '')}->{a.get('failures_after', '')} improved={imp} regressed={reg}")
    elif diag is not None:
        lines += ["", f"Target: `{diag.target_signature.key}` -> module **{diag.target_module}**", "", diag.rationale, "", "## Candidates"]
        for a in attempts:
            if a.get("error") and "candidate" not in a:
                lines.append(f"- attempt {a.get('attempt')}: no candidate ({a['error']}) {a.get('reasons', '')}")
                continue
            lines.append(f"- attempt {a.get('attempt')} {a.get('candidate', '')}: gateA={'PASS' if a.get('gate_a') else 'FAIL'} {a.get('reasons', '')} objective={a.get('objective', '')}")
    lines += ["", f"Verdict: **{summary.get('verdict')}**" + (f" (gate B {summary['gate_b']})" if "gate_b" in summary else ""), f"Directed scenarios added to dev: {summary.get('directed_added', 0)}", ""]
    (rd / "summary.md").write_text("\n".join(lines), encoding="utf-8")
    ar.write_json(rd / "summary.json", summary)


async def run_rounds(ar: RepairArchive, proposer: HarnessEditor, cfg: RoundConfig, *, n_rounds: int) -> list[dict[str, Any]]:
    out = []
    for _ in range(n_rounds):
        s = await run_round(ar, proposer, cfg)
        out.append(s)
        if s.get("verdict") == "no_failures":
            break
    return out
