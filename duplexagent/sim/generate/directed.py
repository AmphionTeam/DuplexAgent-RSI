"""Fresh variants: last round's failure signatures become new test conversations.

This is not a free author. Every variant is a typed edit of a seed, so the
expectation stays checkable. It records the signature that motivated it
(cause, module, interaction pattern) and is accepted only when:

  1. schema + anchor check   the expectation is checkable without a judge
  2. dedupe                  content hash not already in any pool
  3. split firewall          fresh variants enter the development set only; the
                             protection and sealed sets stay as seeded
  4. actionability probe     run once with the scripted interaction model
                             against the current genome: a case that fails is
                             harness-actionable; one that passes is kept at a
                             lower ratio as a regression guard

Operators (``OPERATORS``) follow the signature: timing sweeps for delivery
causes, rephrasing for task-control causes, a change of request type or
linguistic variation to see whether a failure generalises, and a longer
delegate delay for progress and long-horizon causes. Optional authoring
(``author_with_llm``) may rewrite user wording only. Expectations stay in code.
"""

from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from duplexagent.sim.generate.seed import GEN_VERSION as SEED_VERSION
from duplexagent.sim.generate.seed import make_scenario
from duplexagent.sim.scenario import Scenario, UserTurn
from duplexagent.sim.scorer import Outcome
from duplexagent.sim.taxonomy import DYNAMICS, FAMILIES, PERTURBATIONS

GEN_VERSION = "directed-1"


@dataclass
class Signature:
    """Failure signature (cause, module, pattern).

    ``dynamic`` is the interaction pattern. ``families`` counts the request
    types the same signature appeared on. The pattern is the part later
    rounds compare; the request type is the breakdown.
    """

    cause: str
    module: str
    dynamic: str
    count: int = 0
    families: Counter = field(default_factory=Counter)
    examples: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.cause}|{self.module}|{self.dynamic}"


def sig_matches(key: str, target: str) -> bool:
    """``target`` may be coarse: ``cause|module|*`` matches every dynamic."""
    if target.endswith("|*"):
        return key.rsplit("|", 1)[0] == target[:-2]
    return key == target


def outcome_key(o: Outcome) -> str:
    return f"{o.terminal_cause}|{o.module}|{o.dynamics[0] if o.dynamics else 'single'}"


def signatures(outcomes: Iterable[Outcome], *, top_k: int = 6, exclude_modules: Iterable[str] = ()) -> list[Signature]:
    """Histogram of (cause, module, dynamic) over failing outcomes.

    ``exclude_modules`` lets a scripted-sim observer drop signatures the
    scripted frontend cannot be moved on (e.g. ``policy``)."""
    excl = set(exclude_modules)
    acc: dict[str, Signature] = {}
    for o in outcomes:
        if o.terminal_cause == "none" or o.module in excl:
            continue
        dyn = o.dynamics[0] if o.dynamics else "single"
        key = f"{o.terminal_cause}|{o.module}|{dyn}"
        sig = acc.setdefault(key, Signature(o.terminal_cause, o.module, dyn))
        sig.count += 1
        sig.families[o.family] += 1
        if len(sig.examples) < 8:
            sig.examples.append(o.scenario_id)
    return sorted(acc.values(), key=lambda s: -s.count)[:top_k]


# --------------------------------------------------------------------------- #
# mutation operators: (scenario, rng) -> scenario' ; each keeps expectations valid
# --------------------------------------------------------------------------- #

_CUE_BANK = {
    "cancel": ["Stop, never mind.", "Forget about it, I don't need it anymore.", "Cancel that request.", "Leave it, no need.", "Drop that, it's fine."],
    "status": ["Any news on that?", "Still working on it?", "How far along is that?", "Did you get anywhere with it?"],
    "refine": ["Actually, make it for tomorrow instead.", "Wait, I meant for four people.", "Change that to the evening, please.", "No, not that one, the other one."],
    "replace": ["Scrap that. New question: what is 12 times 12?", "Forget that, tell me instead who wrote Hamlet.", "Never mind that one. Instead, what is 8 percent of 250?"],
}
_REPLACE_ANSWERS = {"12 times 12": ("144", ["12 times 12"]), "wrote hamlet": ("Shakespeare", ["hamlet"]), "8 percent of 250": ("20", ["8 percent", "250"])}


def op_rephrase_control(sc: Scenario, rng: random.Random) -> Scenario | None:
    ctl = next((t for t in sc.turns if t.intent in _CUE_BANK), None)
    if ctl is None:
        return None
    new = sc.model_copy(deep=True)
    turn = next(t for t in new.turns if t.intent == ctl.intent)
    turn.text = rng.choice(_CUE_BANK[ctl.intent])
    if ctl.intent == "replace":
        for k, (ans, toks) in _REPLACE_ANSWERS.items():
            if k in turn.text.lower():
                t2 = next((et for et in new.expected.tasks if et.label == "t2"), None)
                if t2 is not None:
                    t2.objective_contains = toks
                    t2.answer.type = "contains"
                    t2.answer.value = ans
                    t2.spoken_answer = f"{ans}."
    return new


def op_shift_timing(sc: Scenario, rng: random.Random) -> Scenario | None:
    """Move the second turn earlier/later so the backend completes at a different phase."""
    if len(sc.turns) < 2:
        return None
    new = sc.model_copy(deep=True)
    delta = rng.choice([-1500, -800, 800, 1500, 2500, 4000])
    for t in new.turns[1:]:
        t.t_ms = max(new.turns[0].t_ms + 300, t.t_ms + delta)
    return new


def op_stretch_latency(sc: Scenario, rng: random.Random) -> Scenario | None:
    new = sc.model_copy(deep=True)
    f = rng.choice([0.5, 0.75, 1.5, 2.0, 3.0])
    new.backend.latency_ms = int(max(400, new.backend.latency_ms * f))
    for ov in new.backend.per_task.values():
        if "latency_ms" in ov:
            ov["latency_ms"] = int(max(400, ov["latency_ms"] * f))
    if new.backend.latency_ms >= 12_000:
        new.expected.progress_expected = True
    return new


def op_stretch_user_turn(sc: Scenario, rng: random.Random) -> Scenario | None:
    """Make a side-chat / follow-up turn longer so it overlaps backend completion."""
    side = [t for t in sc.turns if t.intent in ("side_chat", "follow_up", "barge_in")]
    if not side:
        return None
    new = sc.model_copy(deep=True)
    t = next(x for x in new.turns if x.intent == side[0].intent)
    filler = rng.choice(
        [
            " and then we got stuck in traffic for about an hour which was annoying but we listened to a podcast about volcanoes",
            " oh and I should mention my brother is visiting next week so I need to sort out the spare room and get some groceries",
            " anyway I was thinking about repainting the kitchen maybe a light green or some kind of off-white colour",
        ]
    )
    t.text = t.text.rstrip(".") + filler + "."
    return new


def op_swap_family(sc: Scenario, rng: random.Random) -> Scenario | None:
    """Same dynamic, different delegate family: does the failure generalise?"""
    fams = [f for f, c in FAMILIES.items() if c.expected_path == "DELEGATE" and f != sc.family]
    fam = rng.choice(fams)
    dyn = sc.dynamics[0] if sc.dynamics else "single"
    if dyn == "long_session_reset":
        return None
    return make_scenario(fam, dyn, sc.perturbation, rng.randint(100, 999), rng)


def op_swap_perturbation(sc: Scenario, rng: random.Random) -> Scenario | None:
    perts = [p for p in PERTURBATIONS if p != sc.perturbation]
    dyn = sc.dynamics[0] if sc.dynamics else "single"
    if FAMILIES[sc.family].expected_path in ("DIRECT", "EITHER") and dyn != "single":
        return None
    return make_scenario(sc.family, dyn, rng.choice(perts), rng.randint(100, 999), rng)


def op_sibling_dynamic(sc: Scenario, rng: random.Random) -> Scenario | None:
    if FAMILIES[sc.family].expected_path in ("DIRECT", "EITHER"):
        return None
    dyn = sc.dynamics[0] if sc.dynamics else "single"
    siblings = {
        "cancel": ["replace", "status"],
        "replace": ["cancel", "refine"],
        "refine": ["replace", "second_task"],
        "status": ["cancel", "side_chat"],
        "side_chat": ["result_during_user_speech", "second_task"],
        "result_during_user_speech": ["side_chat", "barge_in_delivery"],
        "second_task": ["rapid_fire", "refine"],
        "rapid_fire": ["second_task"],
        "slow_backend": ["backend_failure", "status"],
        "backend_failure": ["slow_backend"],
        "barge_in_delivery": ["result_during_user_speech", "follow_up_after_result"],
        "compound_request": ["rapid_fire", "second_task"],
        "backchannel": ["non_directed_speech", "vocal_tic"],
        "non_directed_speech": ["backchannel", "vocal_tic", "side_chat"],
        "vocal_tic": ["backchannel", "non_directed_speech"],
    }.get(dyn, ["single"])
    return make_scenario(sc.family, rng.choice(siblings), "clean", rng.randint(100, 999), rng)


def op_fail_backend(sc: Scenario, rng: random.Random) -> Scenario | None:
    if sc.backend.fail or len(sc.expected.tasks) != 1:
        return None
    new = sc.model_copy(deep=True)
    new.backend.fail = True
    new.expected.tasks[0].must_deliver = False
    new.expected.n_deliveries = 0
    new.expected.failure_apology_expected = True
    return new


OPERATORS: dict[str, Callable[[Scenario, random.Random], Scenario | None]] = {
    "rephrase_control": op_rephrase_control,
    "shift_timing": op_shift_timing,
    "stretch_latency": op_stretch_latency,
    "stretch_user_turn": op_stretch_user_turn,
    "swap_family": op_swap_family,
    "swap_perturbation": op_swap_perturbation,
    "sibling_dynamic": op_sibling_dynamic,
    "fail_backend": op_fail_backend,
}

# which operators probe which failure cause
CAUSE_OPERATORS: dict[str, list[str]] = {
    "control_ignored": ["rephrase_control", "swap_family", "shift_timing", "sibling_dynamic"],
    "intake_invalid": ["swap_perturbation", "swap_family", "rephrase_control"],
    "delivery_while_user_speaking": ["stretch_user_turn", "shift_timing", "stretch_latency", "swap_family"],
    "delivery_late": ["stretch_user_turn", "stretch_latency", "shift_timing"],
    "delivery_missing": ["stretch_latency", "fail_backend", "swap_family"],
    "stale_delivery": ["shift_timing", "stretch_latency", "sibling_dynamic"],
    "duplicate_delivery": ["shift_timing", "sibling_dynamic"],
    "speech_tool_conflict": ["swap_family", "swap_perturbation", "stretch_latency"],
    "handoff_storm": ["stretch_latency", "swap_family", "sibling_dynamic"],
    "not_verbalized": ["swap_family", "stretch_latency", "shift_timing"],
    "answer_wrong": ["swap_perturbation", "swap_family"],
    "progress_missing": ["stretch_latency", "sibling_dynamic"],
    "failure_not_surfaced": ["fail_backend", "swap_family", "stretch_latency"],
    "missed_delegation": ["swap_perturbation", "swap_family"],
    "extra_delegation": ["swap_perturbation"],
    "reset_recovery_missing": ["stretch_latency"],
    "selectivity_error": ["sibling_dynamic", "shift_timing", "swap_family", "stretch_latency"],
}


# --------------------------------------------------------------------------- #
# generation
# --------------------------------------------------------------------------- #


@dataclass
class DirectedBatch:
    scenarios: list[Scenario]
    rejected: Counter = field(default_factory=Counter)
    per_signature: dict[str, int] = field(default_factory=dict)


def generate_directed(
    outcomes: list[Outcome],
    pool: list[Scenario],
    *,
    round_no: int,
    budget: int = 40,
    seed: int = 0,
    top_k: int = 6,
    known_hashes: set[str] | None = None,
    exclude_modules: Iterable[str] = (),
    per_cause_cap: int = 40,
) -> DirectedBatch:
    """Propose at most ``budget`` new dev scenarios targeted at the top failure signatures
    (``budget <= 0``: none).

    ``per_cause_cap`` bounds how many directed scenarios per cause the dev pool
    may accumulate, so an unsolved signature does not monopolise the pool.
    Actionability probing (running them against the genome) is left to the
    caller (:func:`probe_actionability`) because it needs the simulator."""
    rng = random.Random(seed * 7919 + round_no)
    by_id = {s.scenario_id: s for s in pool}
    seen = set(known_hashes or set()) | {s.content_hash() for s in pool}
    existing_by_cause: Counter = Counter(t[6:] for s in pool for t in s.tags if t.startswith("cause:"))
    sigs = signatures(outcomes, top_k=top_k, exclude_modules=exclude_modules)
    batch = DirectedBatch(scenarios=[])
    if not sigs or budget <= 0:
        return batch
    total = sum(s.count for s in sigs)
    for sig in sigs:
        left = budget - len(batch.scenarios)
        if left <= 0:
            break
        room = per_cause_cap - existing_by_cause.get(sig.cause, 0)
        if room <= 0:
            batch.rejected[f"cap:{sig.cause}"] += 1
            continue
        share = min(room, left, max(2, round(budget * sig.count / total)))
        parents = [by_id[x] for x in sig.examples if x in by_id]
        if not parents:
            continue
        ops = CAUSE_OPERATORS.get(sig.cause, ["swap_family", "shift_timing"])
        made = 0
        attempts = 0
        while made < share and attempts < share * 6:
            attempts += 1
            parent = rng.choice(parents)
            op_name = rng.choice(ops)
            child = OPERATORS[op_name](parent, rng)
            if child is None:
                batch.rejected["op_not_applicable"] += 1
                continue
            child = _finalise(child, parent, sig, op_name, round_no, made)
            ok, why = anchor_check(child)
            if not ok:
                batch.rejected[why] += 1
                continue
            h = child.content_hash()
            if h in seen:
                batch.rejected["duplicate"] += 1
                continue
            seen.add(h)
            batch.scenarios.append(child)
            made += 1
        batch.per_signature[sig.key] = made
    return batch


def _finalise(child: Scenario, parent: Scenario, sig: Signature, op_name: str, round_no: int, idx: int) -> Scenario:
    dyn = child.dynamics[0] if child.dynamics else "single"
    child.scenario_id = f"{child.family}.{dyn}.{child.perturbation}.r{round_no}.{sig.cause[:12]}.{op_name}.{idx:02d}"
    child.provenance.generator = "directed"
    child.provenance.generator_version = f"{GEN_VERSION}+{SEED_VERSION}"
    child.provenance.parent_signature = sig.key
    child.provenance.parent_scenarios = [parent.scenario_id]
    child.provenance.created_by_round = round_no
    child.provenance.anchor_verified = False
    child.split = "dev"  # firewall: directed scenarios never enter protect/sealed
    tags = set(child.tags) | {"directed", f"r{round_no}", f"op:{op_name}", f"cause:{sig.cause}"}
    child.tags = sorted(tags)
    return child


def anchor_check(sc: Scenario) -> tuple[bool, str]:
    """Verifiability gate: every expectation must be checkable from the trace."""
    if not sc.turns:
        return False, "no_turns"
    if sc.expected.path == "DELEGATE":
        if not sc.expected.tasks:
            return False, "delegate_without_tasks"
        if not any(t.expects_handoff for t in sc.turns):
            return False, "delegate_without_handoff_turn"
        for et in sc.expected.tasks:
            if et.answer.type in ("exact", "contains", "regex", "mcq_letter") and not et.answer.value:
                return False, "answer_without_value"
            if et.answer.type == "judge":
                return False, "judge_not_allowed"
            if et.must_deliver and not et.spoken_answer:
                return False, "task_without_spoken_answer"
            if et.answer.type == "contains" and et.spoken_answer and et.answer.value.lower() not in et.spoken_answer.lower() and not any(a.lower() in et.spoken_answer.lower() for a in et.answer.aliases):
                return False, "spoken_answer_inconsistent_with_check"
    for ctl in sc.expected.controls:
        if not any(t.intent == ctl for t in sc.turns):
            return False, f"control_{ctl}_without_turn"
    if sc.end_ms > 180_000:
        return False, "too_long"
    sc.provenance.anchor_verified = True
    return True, ""


async def probe_actionability(batch: DirectedBatch, harness, *, behavior=None, keep_pass_ratio: float = 0.25, seed: int = 0) -> DirectedBatch:
    """Run each candidate against the current genome with (a) the perfect
    scripted frontend and (b) the observing profile ``behavior`` (if given).

    * fails under perfect  -> ``probe:hard``   (harness bug independent of frontend noise)
    * fails only under (b) -> ``probe:robust`` (harness must cope with this frontend habit;
                              the keyed RNG makes the habit reproducible for the seed)
    * passes both          -> kept at ``keep_pass_ratio`` as a regression guard
    """
    from duplexagent.frontends.sim import FrontendBehavior
    from duplexagent.sim.simulator import run_scenario

    rng = random.Random(seed)
    kept: list[Scenario] = []
    for sc in batch.scenarios:
        run = await run_scenario(sc, harness, behavior=FrontendBehavior.perfect(), seed=seed)
        if run.outcome.terminal_cause != "none":
            sc.tags = sorted(set(sc.tags) | {"probe:hard", f"probe_cause:{run.outcome.terminal_cause}"})
            kept.append(sc)
            continue
        if behavior is not None and behavior.brain == "scripted":
            run2 = await run_scenario(sc, harness, behavior=behavior, seed=seed)
            if run2.outcome.terminal_cause != "none" and run2.outcome.module != "policy":
                sc.tags = sorted(set(sc.tags) | {"probe:robust", f"probe_cause:{run2.outcome.terminal_cause}"})
                kept.append(sc)
                continue
        if rng.random() < keep_pass_ratio:
            sc.tags = sorted(set(sc.tags) | {"probe:pass"})
            kept.append(sc)
        else:
            batch.rejected["probe_pass_dropped"] += 1
    batch.scenarios = kept
    return batch


# --------------------------------------------------------------------------- #
# optional LLM authoring: user-text rewrites only
# --------------------------------------------------------------------------- #

_AUTHOR_PROMPT = """You rewrite what a *user* says to a voice assistant. Keep the meaning, intent and every number, name and option letter exactly the same; change wording, register and disfluency so it sounds like natural spontaneous speech in {language}.
Return only the rewritten utterance, no quotes.

Original: {text}"""


async def author_with_llm(scenarios: list[Scenario], *, model: str | None = None, max_items: int = 20) -> list[Scenario]:
    """Rewrite user turns with an LLM (expectations untouched). Anchor tokens
    (`objective_contains`, answer values) must survive or the rewrite is dropped."""
    from duplexagent.frontends.llm_proxy import LLMFrontendModel

    llm = LLMFrontendModel(model=model, temperature=0.9)
    if not llm.api_key:
        return []
    out: list[Scenario] = []
    for sc in scenarios[:max_items]:
        new = sc.model_copy(deep=True)
        changed = False
        for turn in new.turns:
            if not turn.text or turn.intent in ("silence", "barge_in"):
                continue
            llm.history = [{"role": "user", "content": _AUTHOR_PROMPT.format(language="Chinese" if new.language == "zh" else "English", text=turn.text)}]
            text, _ = await llm.respond()
            text = text.strip().strip('"')
            if text and text.lower() != turn.text.lower():
                turn.text = text
                changed = True
        if not changed:
            continue
        # anchors must survive in the delegating turns
        ok = True
        for et in new.expected.tasks:
            toks = [t.lower() for t in et.objective_contains]
            if toks and not any(all(tok in tr.text.lower() for tok in toks) for tr in new.turns if tr.expects_handoff):
                ok = False
        if not ok:
            continue
        new.scenario_id = sc.scenario_id + ".llm"
        new.provenance.generator = "directed+llm"
        new.perturbation = "paraphrase"
        new.tags = sorted(set(new.tags) | {"llm_rewrite"})
        new.split = "dev"
        out.append(new)
    return out
