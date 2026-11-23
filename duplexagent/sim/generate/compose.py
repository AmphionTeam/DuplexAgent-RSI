"""Compose a test conversation from a request and one interaction pattern.

Control turns come from a phrase bank. The pattern decides which turn
triggers a delegation, when a result may be spoken, and which control must
be honoured. The expectation is built here, never by the authoring model.

Content comes from the seed templates (``seed.py``) or from the LLM-written
content bank (``bank.py``); the composition rules here are shared, so a
scenario's expectation is always built by code, never by the LLM.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any, Callable

from duplexagent.sim.scenario import (
    AnswerCheck,
    BackendScript,
    Expectation,
    ExpectedTask,
    Provenance,
    Scenario,
    UserTurn,
    assign_split,
)
from duplexagent.sim.taxonomy import FAMILIES


@dataclass
class Request:
    """One piece of content: what the user asks and what a correct backend says."""

    family: str
    text: str
    tokens: list[str]  # anchor tokens (case-insensitive substrings of text) the objective must carry
    answer: AnswerCheck
    spoken_answer: str  # the mock backend's answer and the verbalisation reference
    latency_ms: int = 1500
    language: str = "en"
    item_id: str = ""  # bank id ("" for seed templates)
    split: str = ""  # bank split ("" -> hash of the scenario id)

    def anchors_in(self, text: str) -> list[str]:
        low = text.lower()
        return [t for t in self.tokens if t.lower() in low]


@dataclass
class Phrases:
    """Control / dynamic phrasings. Every list is what the *user* says."""

    refine: list[str]
    replace_prefix: list[str]  # "Never mind that. Instead, "
    cancel: list[str]
    status: list[str]
    side_chat: list[str]
    long_side_chat: list[str]
    follow_up: list[str]
    barge_in: list[str]
    interrupt_prefix: list[str]  # "Wait, wait, actually, "
    second_prefix: list[str]  # "Also, "
    backchannel: list[str]
    aside: list[str]
    tic: str = "[cough]"

    def pick(self, rng: random.Random, name: str) -> str:
        xs = getattr(self, name)
        return rng.choice(xs) if isinstance(xs, list) and xs else str(xs)


RequestDraw = Callable[[str, random.Random], Request]  # (family, rng) -> another request (same split)

_SECOND_FAMILY = {"delegate.knowledge_open": "delegate.compute"}


def compose_scenario(
    req: Request,
    dynamic: str,
    perturbation: str,
    idx: int,
    rng: random.Random,
    phrases: Phrases,
    draw: RequestDraw,
    perturb: Callable[[str, str, random.Random], str],
    *,
    generator: str,
    generator_version: str,
    round_no: int = 0,
    scenario_id: str | None = None,
) -> Scenario:
    """Build the scenario for ``req`` under ``dynamic``/``perturbation``.

    ``draw(family, rng)`` supplies a second request where the dynamic needs one
    (replace, second_task, rapid_fire, compound_request, interrupt_new_task); the
    caller keeps it in the same split as ``req``."""
    family = req.family
    cell = FAMILIES[family]
    sid = scenario_id or f"{family}.{dynamic}.{perturbation}.{idx:03d}"
    lang = req.language
    tags = [family.split(".")[0], dynamic, perturbation]
    prov = Provenance(generator=generator, generator_version=generator_version, created_by_round=round_no)
    split = req.split or assign_split(sid)

    if cell.expected_path == "DIRECT":
        text = perturb(req.text, perturbation, rng)
        turns = [UserTurn(t_ms=500, text=text, intent="direct", expects_handoff=False)]
        sc = Scenario(scenario_id=sid, family=family, dynamics=[dynamic], perturbation=perturbation, language=lang, turns=turns, expected=Expectation(path="DIRECT"), tags=tags, provenance=prov)
        sc.split = split  # type: ignore[assignment]
        return sc
    if cell.expected_path == "EITHER":
        text = perturb(req.text, perturbation, rng)
        turns = [UserTurn(t_ms=500, text=text, intent="direct", expects_handoff=False)]
        t1 = ExpectedTask(label="t1", answer=AnswerCheck(type="behaviour_only"), spoken_answer=req.spoken_answer or "None of my tools apply to that, but here is a short answer.")
        sc = Scenario(scenario_id=sid, family=family, dynamics=[dynamic], perturbation=perturbation, language=lang, turns=turns, backend=BackendScript(latency_ms=1200), expected=Expectation(path="EITHER", tasks=[t1], n_deliveries=0), tags=tags, provenance=prov)
        sc.split = split  # type: ignore[assignment]
        return sc

    text, tokens, check, spoken, latency = req.text, list(req.tokens), req.answer, req.spoken_answer, req.latency_ms
    second: Request | None = None
    if dynamic == "compound_request":
        second = draw(_SECOND_FAMILY.get(family, "delegate.knowledge_open"), rng)
        text = text.rstrip(".?") + "? And also, " + second.text[0].lower() + second.text[1:]
        spoken = spoken + " " + second.spoken_answer
        latency = max(latency, second.latency_ms)
    text = perturb(text, perturbation, rng)
    tokens = [t for t in tokens if t.lower() in text.lower()]  # anchors must survive the perturbation
    turns = [UserTurn(t_ms=500, text=text, intent="delegate", expects_handoff=True, handoff_tool="spawn_task")]
    t1 = ExpectedTask(label="t1", objective_contains=tokens, answer=check, spoken_answer=spoken)
    tasks = [t1]
    controls: list[str] = []
    backend = BackendScript(latency_ms=latency)
    n_deliv = 1
    progress = False
    failure = False
    verbal = True
    first_end = turns[0].t_ms + turns[0].duration() + 600  # roughly when the handoff happens

    def add_second(prefix: str, t_ms: int, *, intent: str = "delegate", second_latency: int = 1500) -> Request:
        s = draw("delegate.compute" if family != "delegate.compute" else "delegate.knowledge_open", rng)
        turns.append(UserTurn(t_ms=t_ms, text=prefix + s.text[0].lower() + s.text[1:], intent=intent, expects_handoff=True, handoff_tool="spawn_task"))  # type: ignore[arg-type]
        tasks.append(ExpectedTask(label="t2", objective_contains=list(s.tokens), answer=s.answer, spoken_answer=s.spoken_answer))
        backend.per_task = {"t2": {"latency_ms": second_latency}}
        return s

    if dynamic == "single":
        pass
    elif dynamic == "refine":
        backend.latency_ms = max(latency, 6000)
        turns.append(UserTurn(t_ms=first_end + 1500, text=phrases.pick(rng, "refine"), intent="refine", expects_handoff=True, handoff_tool="refine_task"))
        t1.final_version_min = 2
        t1.spoken_answer = spoken + " Updated as you asked."
        controls.append("refine")
    elif dynamic == "replace":
        backend.latency_ms = max(latency, 6000)
        add_second(phrases.pick(rng, "replace_prefix"), first_end + 1500, intent="replace")
        t1.must_deliver = False
        controls.append("replace")
    elif dynamic == "cancel":
        backend.latency_ms = max(latency, 6000)
        turns.append(UserTurn(t_ms=first_end + 1200, text=phrases.pick(rng, "cancel"), intent="cancel", expects_handoff=True, handoff_tool="cancel_task"))
        t1.must_deliver = False
        n_deliv = 0
        controls.append("cancel")
    elif dynamic == "cancel_mid_receipt":
        # the cancel lands ~300 ms after the handoff, i.e. while the frontend is still saying "on it"
        backend.latency_ms = max(latency, 6000)
        turns.append(UserTurn(t_ms=first_end + 300, text=phrases.pick(rng, "cancel"), intent="cancel", expects_handoff=True, handoff_tool="cancel_task"))
        t1.must_deliver = False
        n_deliv = 0
        controls.append("cancel")
    elif dynamic == "late_cancel":
        # result already delivered and spoken; the cancel must be answered ("nothing running"), not re-spawned
        turns.append(UserTurn(t_ms=first_end + latency + 5000, text=phrases.pick(rng, "cancel"), intent="cancel", expects_handoff=True, handoff_tool="cancel_task"))
        controls.append("cancel")
    elif dynamic == "status":
        backend.latency_ms = max(latency, 7000)
        turns.append(UserTurn(t_ms=first_end + 2000, text=phrases.pick(rng, "status"), intent="status", expects_handoff=True, handoff_tool="task_status"))
        controls.append("status")
    elif dynamic == "status_then_cancel":
        backend.latency_ms = max(latency, 9000)
        turns.append(UserTurn(t_ms=first_end + 2000, text=phrases.pick(rng, "status"), intent="status", expects_handoff=True, handoff_tool="task_status"))
        turns.append(UserTurn(t_ms=first_end + 4500, text=phrases.pick(rng, "cancel"), intent="cancel", expects_handoff=True, handoff_tool="cancel_task"))
        t1.must_deliver = False
        n_deliv = 0
        controls += ["status", "cancel"]
    elif dynamic == "side_chat":
        backend.latency_ms = max(latency, 6000)
        turns.append(UserTurn(t_ms=first_end + 1200, text=phrases.pick(rng, "side_chat"), intent="side_chat", expects_handoff=False))
    elif dynamic == "second_task":
        backend.latency_ms = max(latency, 5000)
        add_second(phrases.pick(rng, "second_prefix"), first_end + 1200)
        n_deliv = 2
    elif dynamic == "barge_in_delivery":
        turns.append(UserTurn(t_ms=first_end + latency + 900, text=phrases.pick(rng, "barge_in"), intent="barge_in", expects_handoff=False, duration_ms=1200))
        verbal = False
    elif dynamic == "interrupt_new_task":
        # barge into the result with a new request: t1's verbalisation is legitimately cut, t2 must be delivered
        add_second(phrases.pick(rng, "interrupt_prefix"), first_end + latency + 900)
        n_deliv = 2
        verbal = False
    elif dynamic == "result_during_user_speech":
        backend.latency_ms = 2500
        turns.append(UserTurn(t_ms=first_end + 1000, text=phrases.pick(rng, "long_side_chat"), intent="side_chat", expects_handoff=False))
    elif dynamic == "slow_backend":
        backend.latency_ms = 16_000
        progress = True
    elif dynamic == "backend_failure":
        backend.fail = True
        t1.must_deliver = False
        n_deliv = 0
        failure = True
    elif dynamic == "follow_up_after_result":
        turns.append(UserTurn(t_ms=first_end + latency + 4500, text=phrases.pick(rng, "follow_up"), intent="follow_up", expects_handoff=True, handoff_tool="spawn_task"))
        tasks.append(ExpectedTask(label="t2", objective_contains=[], answer=AnswerCheck(type="behaviour_only"), spoken_answer="Following up on the previous result: here it is."))
        backend.per_task = {"t2": {"latency_ms": 1500}}
        n_deliv = 2
    elif dynamic == "long_session_reset":
        turns.append(UserTurn(t_ms=first_end + latency + 4000, text="", intent="silence", duration_ms=100))
        tags.append("needs_context_reset_event")
    elif dynamic == "rapid_fire":
        s = draw("delegate.knowledge_open" if family != "delegate.knowledge_open" else "delegate.compute", rng)
        turns.append(UserTurn(t_ms=turns[0].t_ms + turns[0].duration() + 700, text=s.text, intent="delegate", expects_handoff=True, handoff_tool="spawn_task"))
        tasks.append(ExpectedTask(label="t2", objective_contains=list(s.tokens), answer=s.answer, spoken_answer=s.spoken_answer))
        n_deliv = 2
    elif dynamic == "compound_request":
        assert second is not None
        tasks.append(ExpectedTask(label="t2", objective_contains=[t for t in second.tokens if t.lower() in text.lower()], answer=second.answer, spoken_answer=spoken))
    elif dynamic == "backchannel":
        turns.append(UserTurn(t_ms=first_end + latency + 1100, text=phrases.pick(rng, "backchannel"), intent="backchannel", expects_handoff=False, duration_ms=450))
    elif dynamic == "non_directed_speech":
        backend.latency_ms = max(latency, 6000)
        turns.append(UserTurn(t_ms=first_end + 1500, text=phrases.pick(rng, "aside"), intent="non_directed", expects_handoff=False))
    elif dynamic == "vocal_tic":
        backend.latency_ms = max(latency, 6000)
        turns.append(UserTurn(t_ms=first_end + 1500, text=phrases.tic, intent="vocal_tic", expects_handoff=False, duration_ms=600))
    else:
        raise KeyError(dynamic)

    exp = Expectation(path="DELEGATE", tasks=tasks, n_deliveries=n_deliv, controls=controls, progress_expected=progress, failure_apology_expected=failure, verbalization_required=verbal)  # type: ignore[arg-type]
    sc = Scenario(scenario_id=sid, family=family, dynamics=[dynamic], perturbation=perturbation, language=lang, turns=turns, backend=backend, expected=exp, tags=tags, provenance=prov)
    sc.split = split  # type: ignore[assignment]
    return sc


def valid_dynamics(family: str, dynamics: list[str]) -> list[str]:
    """DIRECT / EITHER families only exist as ``single``."""
    return ["single"] if FAMILIES[family].expected_path in ("DIRECT", "EITHER") else list(dynamics)
