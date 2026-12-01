"""Exam Planner (``ExamPlanner``): choose what the next exam covers.

The bank is fixed: development, protection, and sealed sets. Each exam draws
a constant-size pool from the development set:

    exam  =  fixed core (the same cases every round)
          +  weighted sample over request type, interaction pattern, and linguistic variation
          +  fresh variants (at most a quota, from last round's failure signatures;
             archived with the round, never appended to the development set)

The planner is a reasoning LLM. It reads the coverage grid, the development
inventory, last round's signatures and verdict, and its previous plan. It
returns a :class:`ExamPlan`; a deterministic sampler turns that into
scenario ids. The JSON keys stay ``family``, ``dynamic``, and ``perturbation``.
Without an API key, or if the plan does not parse, weights are uniform and
fresh variants follow the top signatures.
"""

from __future__ import annotations

import json
import math
import random
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from duplexagent.rsi.repair_archive import RepairArchive
from duplexagent.rsi.observe import Observation
from duplexagent.sim.generate.directed import Signature, generate_directed, outcome_key, sig_matches, signatures
from duplexagent.sim.scenario import Scenario
from duplexagent.sim.scorer import Outcome
from duplexagent.sim.taxonomy import DYNAMICS, FAMILIES, PERTURBATIONS

# Stored axis names: request type, interaction pattern, linguistic variation.
AXES = ("family", "dynamic", "perturbation")
W_MIN, W_MAX = 0.25, 4.0


@dataclass
class ExamPlan:
    round_no: int
    n_pool: int
    n_core: int
    n_new: int
    weights: dict[str, dict[str, float]] = field(default_factory=dict)  # axis -> key -> weight
    floors: dict[str, float] = field(default_factory=dict)  # family -> min share of the weighted part
    new_items: list[dict[str, Any]] = field(default_factory=list)  # [{"signature": key, "n": k}] or [{"family","dynamic","perturbation","n"}]
    dropped_items: list[dict[str, Any]] = field(default_factory=list)  # requests refused (ceiling / stuck signatures)
    n_new_quota: int = 0  # requested quota (n_new is the effective count after generation)
    rationale: str = ""
    prev_eval: str = ""  # the curator's judgement of its previous plan
    source: str = "default"  # llm | default
    model: str = ""

    def to_json(self) -> dict[str, Any]:
        return {"round": self.round_no, "n_pool": self.n_pool, "n_core": self.n_core, "n_new": self.n_new, "n_new_quota": self.n_new_quota, "weights": self.weights, "floors": self.floors, "new_items": self.new_items, "dropped_items": self.dropped_items, "rationale": self.rationale, "prev_eval": self.prev_eval, "source": self.source, "model": self.model}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "ExamPlan":
        return cls(round_no=int(d.get("round", 0)), n_pool=int(d.get("n_pool", 0)), n_core=int(d.get("n_core", 0)), n_new=int(d.get("n_new", 0)), n_new_quota=int(d.get("n_new_quota", 0)), weights=d.get("weights", {}), floors=d.get("floors", {}), new_items=d.get("new_items", []), dropped_items=d.get("dropped_items", []), rationale=d.get("rationale", ""), prev_eval=d.get("prev_eval", ""), source=d.get("source", "default"), model=d.get("model", ""))


# --------------------------------------------------------------------------- #
# inventory / reports (what the curator sees)
# --------------------------------------------------------------------------- #


def _dyn(sc: Scenario) -> str:
    return sc.dynamics[0] if sc.dynamics else "single"


def inventory(pool: list[Scenario]) -> dict[str, Any]:
    return {
        "n": len(pool),
        "family": dict(Counter(s.family for s in pool)),
        "dynamic": dict(Counter(_dyn(s) for s in pool)),
        "perturbation": dict(Counter(s.perturbation for s in pool)),
    }


def cell_report(outcomes: list[Outcome]) -> dict[str, Any]:
    """Fail rates per family / dynamic / perturbation-free cell and the top signatures."""

    def rates(key) -> dict[str, str]:
        tot: Counter = Counter()
        bad: Counter = Counter()
        for o in outcomes:
            k = key(o)
            tot[k] += 1
            if o.terminal_cause != "none":
                bad[k] += 1
        return {k: f"{bad[k]}/{tot[k]}" for k in sorted(tot)}

    return {
        "family": rates(lambda o: o.family),
        "dynamic": rates(lambda o: o.dynamics[0] if o.dynamics else "single"),
        "signatures": [{"key": s.key, "n": s.count, "families": dict(s.families.most_common(3))} for s in signatures(outcomes, top_k=10)],
    }


def plan_outcome(prev: ExamPlan | None, before: Observation | None, after: Observation | None) -> dict[str, Any]:
    """For the cells the previous plan up-weighted: fail counts before/after the round's winner."""
    if prev is None or before is None:
        return {}
    up = {ax: [k for k, w in prev.weights.get(ax, {}).items() if w > 1.0] for ax in AXES}
    out: dict[str, Any] = {"upweighted": up}

    def count(obs: Observation | None, ax: str, key: str) -> str:
        if obs is None:
            return "-"
        tot = bad = 0
        for outs in obs.outcomes.values():
            for o in outs:
                k = o.family if ax == "family" else (o.dynamics[0] if o.dynamics else "single")
                if k == key:
                    tot += 1
                    bad += o.terminal_cause != "none"
        return f"{bad}/{tot}"

    for ax in ("family", "dynamic"):
        out[ax] = {k: {"before": count(before, ax, k), "after": count(after, ax, k)} for k in up.get(ax, [])}
    return out


# --------------------------------------------------------------------------- #
# default plan + sampler
# --------------------------------------------------------------------------- #


def default_plan(round_no: int, *, n_pool: int, n_core: int, n_new: int, last_signatures: list[Signature] | None = None) -> ExamPlan:
    weights = {"family": {f: 1.0 for f in FAMILIES}, "dynamic": {d: 1.0 for d in DYNAMICS}, "perturbation": {p: 1.0 for p in PERTURBATIONS}}
    new_items = [{"signature": s.key, "n": max(1, n_new // max(1, min(3, len(last_signatures))))} for s in (last_signatures or [])[:3]] if n_new else []
    return ExamPlan(round_no=round_no, n_pool=n_pool, n_core=n_core, n_new=n_new, weights=weights, floors={f: 0.02 for f in FAMILIES}, new_items=new_items, rationale="uniform weights; new items around the top signatures of the previous round", source="default")


def stratified_pick(pool: list[Scenario], n: int, *, salt: str = "duplexagent-core-v1") -> list[Scenario]:
    """Fixed subset of ``pool`` (stable across rounds): round-robin over families, inside a
    family round-robin over its (dynamic) cells in salted-hash order, inside a cell hash order.
    Every family is represented before any family gets a second item, so small ``n`` are not
    dominated by the alphabetically first families."""
    import hashlib

    def h(x: str) -> str:
        return hashlib.sha1((salt + x).encode()).hexdigest()

    n = min(n, len(pool))
    fams: dict[str, dict[str, list[Scenario]]] = {}
    for s in pool:
        fams.setdefault(s.family, {}).setdefault(_dyn(s), []).append(s)
    # per family: an ordered list interleaving its cells
    per_family: dict[str, list[Scenario]] = {}
    for fam, cells in fams.items():
        order = sorted(cells, key=lambda d: h(fam + "|" + d))
        for d in order:
            cells[d].sort(key=lambda s: h(s.scenario_id))
        seq: list[Scenario] = []
        k = 0
        while len(seq) < sum(len(v) for v in cells.values()):
            for d in order:
                if k < len(cells[d]):
                    seq.append(cells[d][k])
            k += 1
        per_family[fam] = seq
    out: list[Scenario] = []
    fam_order = sorted(per_family, key=h)
    k = 0
    while len(out) < n:
        added = False
        for fam in fam_order:
            seq = per_family[fam]
            if k < len(seq):
                out.append(seq[k])
                added = True
                if len(out) >= n:
                    break
        if not added:
            break
        k += 1
    return out


def core_ids(dev: list[Scenario], n_core: int, *, salt: str = "duplexagent-core-v1") -> list[str]:
    """Fixed subset of dev, stable across rounds (see :func:`stratified_pick`)."""
    return [s.scenario_id for s in stratified_pick(dev, n_core, salt=salt)]


def _w(plan: ExamPlan, sc: Scenario) -> float:
    w = 1.0
    for ax, key in (("family", sc.family), ("dynamic", _dyn(sc)), ("perturbation", sc.perturbation)):
        w *= float(plan.weights.get(ax, {}).get(key, 1.0))
    return max(W_MIN**3, min(W_MAX**3, w))


def sample_round_pool(dev: list[Scenario], plan: ExamPlan, *, seed: int, core: list[str]) -> list[Scenario]:
    """core + weighted sample without replacement (Efraimidis-Spirakis keys) + family floors."""
    rng = random.Random(seed)
    by_id = {s.scenario_id: s for s in dev}
    chosen: list[Scenario] = [by_id[i] for i in core if i in by_id]
    taken = {s.scenario_id for s in chosen}
    n_weighted = max(0, plan.n_pool - plan.n_new - len(chosen))
    rest = [s for s in dev if s.scenario_id not in taken]
    keyed = sorted(((rng.random() ** (1.0 / _w(plan, s)), s) for s in rest), key=lambda t: -t[0])
    pick = [s for _, s in keyed[:n_weighted]]
    # floors: every family with a floor gets at least floor * n_weighted items (swap in from the tail)
    counts = Counter(s.family for s in pick)
    tail = [s for _, s in keyed[n_weighted:]]
    for fam, share in plan.floors.items():
        need = int(math.ceil(share * n_weighted)) - counts.get(fam, 0)
        cand = [s for s in tail if s.family == fam]
        while need > 0 and cand and pick:
            # drop the lowest-key item of the most over-represented family
            over = max(counts, key=lambda f: counts[f])
            victim = next((s for s in reversed(pick) if s.family == over), None)
            if victim is None:
                break
            pick.remove(victim)
            counts[over] -= 1
            s = cand.pop(0)
            pick.append(s)
            counts[fam] = counts.get(fam, 0) + 1
            need -= 1
    return chosen + pick


def new_items_for_plan(plan: ExamPlan, outcomes: list[Outcome], dev: list[Scenario], *, round_no: int, known_hashes: set[str], blocked: set[str] | None = None) -> list[Scenario]:
    """Directed generation bounded by the plan: per requested signature (or cell) up to ``n``.

    ``blocked`` (ceiling / stuck signatures): no parent outcome with such a key is used. A request
    for a signature that has no failing outcome this round generates nothing. Falling back to
    every failing outcome would turn that request into variants of the dominant signature."""
    if plan.n_new <= 0:
        return []
    blocked = blocked or set()
    outcomes = [o for o in outcomes if o.terminal_cause != "none" and not _blocked(outcome_key(o), blocked)]
    out: list[Scenario] = []
    seen = set(known_hashes)
    for spec in plan.new_items:
        n = int(spec.get("n", 0))
        if n <= 0:
            continue
        if "signature" in spec:
            sub = [o for o in outcomes if sig_matches(outcome_key(o), spec["signature"])]
            if not sub:
                plan.dropped_items.append({**spec, "reason": "no_failing_outcome_last_round"})
                continue
            batch = generate_directed(sub, dev, round_no=round_no, budget=n, known_hashes=seen)
        else:
            sub = [o for o in outcomes if (not spec.get("family") or o.family == spec["family"]) and (not spec.get("dynamic") or (o.dynamics and o.dynamics[0] == spec["dynamic"]))]
            if not sub:
                plan.dropped_items.append({**spec, "reason": "no_failing_outcome_last_round"})
                continue
            batch = generate_directed(sub, dev, round_no=round_no, budget=n, known_hashes=seen)
        for sc in batch.scenarios:
            h = sc.content_hash()
            if h in seen:
                continue
            seen.add(h)
            sc.tags = list(sc.tags) + ["curated"]
            out.append(sc)
        if len(out) >= plan.n_new:
            break
    return out[: plan.n_new]


# --------------------------------------------------------------------------- #
# LLM curator
# --------------------------------------------------------------------------- #

CURATOR_SYSTEM = """You are the Exam Planner for Duplex-Harness-RSI.

Each round draws a fixed-size evaluation pool from the development set. The Harness Editor then proposes genome patches against the actionable failures, and the development (Gate A) and protection (Gate B) gates accept or reject each patch.

## Your role
Choose the round's exam composition by setting:
1. Sampling weights across request types (`family`), interaction patterns (`dynamic`), and linguistic variations (`perturbation`).
2. Optional minimum family floors (`floors`).
3. A small quota of fresh directed variants (`new_items`).

Use the exact JSON axis keys `family`, `dynamic`, and `perturbation`. High-level content groups (conversational, information, reasoning, action) and pattern groups (nominal, task_control, concurrent, overlap, continuity) are descriptive labels only—never emit them as weight keys.

## Planning criteria
- Keep every request family represented so regressions cannot hide.
- Over-sample cells with harness-actionable failures (timing, task control, delivery, receipts, instructions, decisions) rather than cells that fail only because the underlying model lacks factual knowledge.
- Do not chase signatures that the loop has repeatedly failed to move with the same evidence.
- Spend fresh variants on high-impact actionable failures or as regression guards for recently retained repairs.
- You are not an adversary: refilling the pool every round with harder variants of an unmovable signature stalls progress even when the harness improves elsewhere.

## Rotation rule
- Signatures listed under `ceilings` reflect the interaction model's own capability limits: never spend fresh variants on them and do not up-weight their cells.
- Signatures listed under `stuck`, or attempted in two consecutive rounds without a retained repair, must not receive fresh variants either. Rotate the quota to the next actionable signatures and regression guards.
- Keep the fresh-variant share modest: a stable fixed core plus a weighted sample keeps rounds comparable.

Return ONLY a valid JSON object matching the requested schema—no prose or markdown fences."""


def curator_prompt(*, round_no: int, n_pool: int, n_core: int, n_new: int, inv: dict[str, Any], last_report: dict[str, Any] | None, last_summary: dict[str, Any] | None, prev_plan: ExamPlan | None, prev_outcome: dict[str, Any], experience_tail: str, ceilings_md: str = "") -> str:
    tax = {
        "families": {k: f"{v.description} [{v.expected_path}]" for k, v in FAMILIES.items()},
        "dynamics": {k: v.description for k, v in DYNAMICS.items()},
        "perturbations": {k: v.description for k, v in PERTURBATIONS.items()},
    }
    schema = {
        "weights": {"family": {"<family>": "float 0.25..4"}, "dynamic": {"<dynamic>": "float"}, "perturbation": {"<perturbation>": "float"}},
        "floors": {"<family>": "min share 0..0.1"},
        "new_items": [{"signature": "<cause|module|dynamic>", "n": "int"}, {"family": "<family>", "dynamic": "<dynamic>", "n": "int"}],
        "prev_eval": "2-4 sentences: was your previous emphasis useful? what moved?",
        "rationale": "3-6 sentences",
    }
    parts = [
        f"# Round {round_no}. Pool size {n_pool} = {n_core} fixed core + weighted sample + {n_new} new items (quota; new items never accumulate).",
        "",
        "## Taxonomy",
        json.dumps(tax, ensure_ascii=False, indent=0),
        "",
        "## Dev inventory (scenarios available per key)",
        json.dumps(inv, ensure_ascii=False),
        "",
        "## Last round",
        json.dumps(last_summary or {"note": "first round"}, ensure_ascii=False, default=str)[:3000],
        "",
        "## Last round fail rates per cell and top signatures (cause|module|dynamic)",
        json.dumps(last_report or {}, ensure_ascii=False)[:5000],
        "",
        "## Your previous plan and what happened to the cells you up-weighted",
        json.dumps({"plan": prev_plan.to_json() if prev_plan else None, "outcome": prev_outcome}, ensure_ascii=False, default=str)[:4000],
        "",
        "## Frontend ceilings, stuck signatures and attempt history (rotation rule applies)",
        ceilings_md or "(none declared yet)",
        "",
        "## Experience tail (candidates tried so far)",
        experience_tail[-3000:] or "(none)",
        "",
        "Keys you omit get weight 1.0. Weights outside 0.25..4 are clipped. The sum of new_items.n must be <= the quota. new_items on a ceiling / stuck signature are dropped, and so is a signature that did not fail last round (variants are derived from last round's failing runs: a signature without one generates nothing). Under-spending the quota is fine - the pool fills from the weighted sample.",
        f"Return one JSON object with schema {json.dumps(schema)}.",
    ]
    return "\n".join(parts)


def _blocked(sig: str, blocked: set[str]) -> bool:
    from duplexagent.sim.generate.directed import sig_matches

    return any(sig_matches(b, sig) or sig_matches(sig, b) for b in blocked)


def parse_plan(obj: Any, *, round_no: int, n_pool: int, n_core: int, n_new: int, blocked: set[str] | None = None) -> ExamPlan:
    """``blocked``: signature keys (ceiling / stuck) no new item may be generated for; a request
    on them is dropped and its quota is *not* redistributed (the pool fills from the sample)."""
    if not isinstance(obj, dict):
        raise ValueError("plan is not an object")
    blocked = blocked or set()
    plan = default_plan(round_no, n_pool=n_pool, n_core=n_core, n_new=n_new)
    plan.dropped_items = []
    w = obj.get("weights") or {}
    for ax, keys in (("family", FAMILIES), ("dynamic", DYNAMICS), ("perturbation", PERTURBATIONS)):
        for k, v in (w.get(ax) or {}).items():
            if k in keys:
                try:
                    plan.weights[ax][k] = max(W_MIN, min(W_MAX, float(v)))
                except (TypeError, ValueError):
                    continue
    for k, v in (obj.get("floors") or {}).items():
        if k in FAMILIES:
            try:
                plan.floors[k] = max(0.0, min(0.1, float(v)))
            except (TypeError, ValueError):
                continue
    items = []
    budget = n_new
    for spec in obj.get("new_items") or []:
        if not isinstance(spec, dict):
            continue
        n = int(spec.get("n", 0) or 0)
        n = min(n, budget)
        if n <= 0:
            continue
        if "signature" in spec:
            if _blocked(str(spec["signature"]), blocked):
                plan.dropped_items.append({"signature": str(spec["signature"]), "n": n, "reason": "ceiling_or_stuck"})
                continue
            items.append({"signature": str(spec["signature"]), "n": n})
        elif spec.get("family") in FAMILIES or spec.get("dynamic") in DYNAMICS:
            items.append({k: spec.get(k) for k in ("family", "dynamic", "perturbation") if spec.get(k)} | {"n": n})
        else:
            continue
        budget -= n
    if items:
        plan.new_items = items
    plan.rationale = str(obj.get("rationale") or "")[:2000]
    plan.prev_eval = str(obj.get("prev_eval") or "")[:1500]
    plan.source = "llm"
    return plan


class ExamPlanner:
    """Exam Planner. A reasoning model, with a uniform plan when no key is set."""

    def __init__(self, *, mode: str = "llm", model: str | None = None) -> None:
        self.mode = mode
        self.llm = None
        if mode == "llm":
            from duplexagent.sim.generate.llm import LLM

            self.llm = LLM(model=model) if model else LLM()
            self.llm.temperature = 0.3
            if not self.llm.available():
                self.llm = None

    def plan(self, ar: RepairArchive, *, round_no: int, dev: list[Scenario], n_pool: int, n_core: int, n_new: int, actionable_modules: tuple[str, ...] | None = None, ceilings: dict[str, dict[str, Any]] | None = None) -> ExamPlan:
        """``ceilings``: the active ceiling / stuck state (rsi.ceilings.detect); no new item is
        generated for those signatures, and the fallback plan skips them too."""
        from duplexagent.rsi import ceilings as _ceil

        rd = ar.round_dir(round_no)
        active = ceilings or {}
        blocked = set(active)
        ceilings_md = _ceil.render_md(active, _ceil.signature_histories(ar)) if active or ar.experience() else ""
        last_n = round_no - 1
        last_summary = ar.read_json(ar.round_dir(last_n) / "summary.json") if last_n >= 1 else None
        last_obs = ar.read_json(ar.round_dir(last_n) / "observe.json") if last_n >= 1 else None
        prev_plan_j = ar.read_json(ar.round_dir(last_n) / "curation.json") if last_n >= 1 else None
        prev_plan = ExamPlan.from_json(prev_plan_j) if prev_plan_j else None
        last_outs: list[Outcome] = []
        if last_obs:
            for outs in (last_obs.get("outcomes") or {}).values():
                last_outs += [Outcome.model_validate(o) for o in outs]
        last_report = cell_report(last_outs) if last_outs else None
        excl = [m for m in ("policy", "intake", "hold", "deliver", "memory", "worker") if actionable_modules and m not in actionable_modules]
        last_sigs = [s for s in (signatures(last_outs, top_k=8, exclude_modules=excl) if last_outs else []) if not _blocked(s.key, blocked)][:5]
        prev_outcome = ar.read_json(ar.round_dir(last_n) / "plan_outcome.json", {}) if last_n >= 1 else {}
        fallback = default_plan(round_no, n_pool=n_pool, n_core=n_core, n_new=n_new, last_signatures=last_sigs)
        fallback.n_new_quota = n_new
        if self.llm is None:
            plan = fallback
        else:
            exp = ar.root / "EXPERIENCE.md"
            prompt = curator_prompt(round_no=round_no, n_pool=n_pool, n_core=n_core, n_new=n_new, inv=inventory(dev), last_report=last_report, last_summary=last_summary, prev_plan=prev_plan, prev_outcome=prev_outcome, experience_tail=exp.read_text(encoding="utf-8") if exp.exists() else "", ceilings_md=ceilings_md)
            if actionable_modules:
                prompt += f"\n\nOnly these modules can be changed this round: {list(actionable_modules)}. Signatures attributed to other modules are not actionable; do not spend new items on them."
            (rd / "curator_request.md").write_text(prompt, encoding="utf-8")
            try:
                obj = self.llm.chat_json(CURATOR_SYSTEM, prompt, tag="curator", max_tokens=3000)
                (rd / "curator_raw.json").write_text(json.dumps(obj, indent=1, ensure_ascii=False), encoding="utf-8")
                plan = parse_plan(obj, round_no=round_no, n_pool=n_pool, n_core=n_core, n_new=n_new, blocked=blocked)
                plan.model = self.llm.model
                plan.n_new_quota = n_new
                if not plan.new_items and fallback.new_items:
                    plan.new_items = fallback.new_items
            except Exception as exc:  # noqa: BLE001
                (rd / "curator_error.txt").write_text(f"{type(exc).__name__}: {exc}", encoding="utf-8")
                plan = fallback
        ar.write_json(rd / "curation.json", plan.to_json())
        return plan


def curation_md(plan: ExamPlan, pool: list[Scenario], new_items: list[Scenario], core: list[str]) -> str:
    inv = inventory(pool)
    lines = [f"# Curation r{plan.round_no:03d} ({plan.source}{' ' + plan.model if plan.model else ''})", "", f"Pool {len(pool)} = core {len(core)} + weighted {len(pool) - len(core) - len(new_items)} + new {len(new_items)} (quota {plan.n_new_quota or plan.n_new})", ""]
    if plan.prev_eval:
        lines += ["## Previous plan, evaluated", plan.prev_eval, ""]
    lines += ["## Rationale", plan.rationale or "(default plan)", "", "## Weights (only != 1.0)"]
    for ax in AXES:
        ws = {k: v for k, v in plan.weights.get(ax, {}).items() if abs(v - 1.0) > 1e-9}
        if ws:
            lines.append(f"- {ax}: " + ", ".join(f"{k}={v:g}" for k, v in sorted(ws.items(), key=lambda t: -t[1])))
    lines += ["", "## New items", *(f"- {json.dumps(s)}" for s in plan.new_items), *(f"  - {s.scenario_id} <- {s.provenance.parent_signature}" for s in new_items[:40])]
    if plan.dropped_items:
        lines += ["", "## Requests refused (ceiling / stuck signatures - rotation rule)", *(f"- {json.dumps(s)}" for s in plan.dropped_items)]
    lines += ["", "## Resulting pool inventory", f"- family: {inv['family']}", f"- dynamic: {inv['dynamic']}", f"- perturbation: {inv['perturbation']}", ""]
    return "\n".join(lines)
