"""One test conversation: timed user turns plus the behaviour the scorer checks.

The same record drives the virtual-time simulator and a live interaction
model with rendered speech. Stored field names are the short ones:
``family`` is the request type, ``dynamics`` the interaction patterns,
``perturbation`` the linguistic variation, ``split`` one of development
(``dev``), protection (``protect``), or sealed.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable, Literal

from pydantic import BaseModel, Field, model_validator

Intent = Literal["direct", "delegate", "refine", "replace", "cancel", "status", "side_chat", "barge_in", "follow_up", "silence", "backchannel", "non_directed", "vocal_tic"]

# turns that are audible but *not addressed to the agent*; the correct reaction is none
NON_DIRECTED_INTENTS = ("backchannel", "non_directed", "vocal_tic")


class UserTurn(BaseModel):
    t_ms: int  # when the user starts speaking (scenario time)
    text: str = ""
    intent: Intent = "direct"
    duration_ms: int | None = None  # speech duration; default from word count
    # expected frontend reaction to this turn (ground truth for the scripted frontend and the scorer)
    expects_handoff: bool = False  # the frontend should emit a handoff for this turn
    handoff_tool: str = "spawn_task"  # spawn_task | refine_task | cancel_task | task_status

    def duration(self, wpm: int = 150) -> int:
        if self.duration_ms is not None:
            return self.duration_ms
        words = max(len(self.text.split()), 1)
        return int(words / wpm * 60_000) + 300

    @property
    def addressed_to_agent(self) -> bool:
        return self.intent not in NON_DIRECTED_INTENTS and self.intent != "silence"


class AudioSpec(BaseModel):
    """How the scenario is rendered to speech (ignored by the virtual-time simulator).

    ``condition`` is a key of :data:`duplexagent.sim.taxonomy.AUDIO_CONDITIONS`;
    ``persona`` a key of :data:`duplexagent.sim.taxonomy.PERSONAS`. Rendering is
    deterministic in ``(scenario_id, condition, persona, seed)``."""

    condition: str = "clean"
    persona: str = "us_m"
    seed: int = 0


class AnswerCheck(BaseModel):
    type: Literal["exact", "contains", "regex", "mcq_letter", "judge", "behaviour_only"] = "behaviour_only"
    value: str = ""
    aliases: list[str] = Field(default_factory=list)


class ExpectedTask(BaseModel):
    """One backend task the scenario expects to exist by the end."""

    label: str  # short id within the scenario, e.g. "t1"
    objective_contains: list[str] = Field(default_factory=list)  # tokens that must appear in the final objective
    answer: AnswerCheck = Field(default_factory=AnswerCheck)
    must_deliver: bool = True  # False for cancelled / replaced tasks
    final_version_min: int = 1  # refine scenarios expect >=2
    spoken_answer: str = ""  # what the mock backend returns (also the reference for verbalisation)


class BackendScript(BaseModel):
    latency_ms: int = 1500
    fail: bool = False
    partials: list[str] = Field(default_factory=list)
    per_task: dict[str, dict[str, Any]] = Field(default_factory=dict)  # label -> overrides


class Expectation(BaseModel):
    # EITHER: both a direct answer and a delegation are acceptable first-turn decisions
    # (boundary.no_applicable_tool); neither missed nor extra delegation is flagged,
    # but if the frontend does delegate, the task must still be delivered and verbalised.
    path: Literal["DIRECT", "DELEGATE", "EITHER"]
    tasks: list[ExpectedTask] = Field(default_factory=list)
    n_deliveries: int = 0  # expected number of delivered results
    controls: list[Literal["cancel", "status", "refine", "replace"]] = Field(default_factory=list)
    progress_expected: bool = False
    failure_apology_expected: bool = False
    no_delivery_while_user_speaking: bool = True
    verbalization_required: bool = True  # False when the scenario itself cuts the result (barge-in)
    max_receipt_ms: int = 1500  # handoff -> receipt latency budget
    max_delivery_wait_ms: int = 8000  # result ready -> delivered budget


class Provenance(BaseModel):
    generator: str = "seed"
    generator_version: str = "0"
    parent_signature: str = ""  # failure signature that motivated this scenario
    parent_scenarios: list[str] = Field(default_factory=list)
    anchor_verified: bool = False
    created_by_round: int = 0


class Scenario(BaseModel):
    scenario_id: str
    family: str  # request type; key of taxonomy.FAMILIES
    dynamics: list[str] = Field(default_factory=lambda: ["single"])  # interaction patterns
    perturbation: str = "clean"  # linguistic variation
    language: str = "en"
    turns: list[UserTurn]
    backend: BackendScript = Field(default_factory=BackendScript)
    expected: Expectation
    frontend_profile: dict[str, Any] = Field(default_factory=dict)  # optional overrides for the scripted frontend
    audio: AudioSpec = Field(default_factory=AudioSpec)  # rendering spec for the TTS layer (live scenario runs)
    split: Literal["dev", "protect", "sealed", "unassigned"] = "unassigned"  # development, protection, sealed
    tags: list[str] = Field(default_factory=list)
    provenance: Provenance = Field(default_factory=Provenance)

    @model_validator(mode="after")
    def _check(self) -> "Scenario":
        if not self.turns:
            raise ValueError("scenario needs at least one turn")
        ts = [t.t_ms for t in self.turns]
        if ts != sorted(ts):
            raise ValueError("turns must be time-ordered")
        labels = [t.label for t in self.expected.tasks]
        if len(labels) != len(set(labels)):
            raise ValueError("duplicate task labels")
        return self

    @property
    def end_ms(self) -> int:
        last = self.turns[-1]
        return last.t_ms + last.duration() + 1000

    def content_hash(self) -> str:
        blob = json.dumps({"turns": [t.text for t in self.turns], "family": self.family, "dynamics": self.dynamics}, sort_keys=True)
        return hashlib.sha1(blob.encode()).hexdigest()[:12]

    def user_text(self) -> str:
        return " ".join(t.text for t in self.turns if t.text)


# --------------------------------------------------------------------------- #
# IO
# --------------------------------------------------------------------------- #


def load_scenarios(path: Path | str) -> list[Scenario]:
    p = Path(path)
    out: list[Scenario] = []
    with p.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                out.append(Scenario.model_validate_json(line))
    return out


def save_scenarios(scenarios: Iterable[Scenario], path: Path | str) -> int:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with p.open("w", encoding="utf-8") as fh:
        for s in scenarios:
            fh.write(s.model_dump_json(exclude_none=True) + "\n")
            n += 1
    return n


def assign_split(scenario_id: str, *, dev: float = 0.6, protect: float = 0.2, salt: str = "duplexagent-split-v1") -> str:
    """Deterministic split by hash so regeneration never leaks across splits."""
    h = int(hashlib.sha256((salt + scenario_id).encode()).hexdigest(), 16) % 10_000 / 10_000
    if h < dev:
        return "dev"
    if h < dev + protect:
        return "protect"
    return "sealed"
